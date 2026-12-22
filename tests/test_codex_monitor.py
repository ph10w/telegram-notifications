import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from notification_fakes import FlakySink, RecordingSink
from tg_notification.codex_monitor import (
    CodexRateLimitMonitor,
    MultiAccountCodexRateLimitMonitor,
    NOTIFICATION_RETRY_SECONDS,
)
from tg_notification.codex_app_server import AccountRateLimitResult
from tg_notification.rate_limit_monitor import run_polling_loop


class RecordingReader:
    def __init__(self, payloads: list[dict[str, object]]) -> None:
        self._payloads = iter(payloads)
        self.read_count = 0

    async def read_rate_limits(self) -> dict[str, object]:
        self.read_count += 1
        return next(self._payloads)


class RecordingAccountReader:
    def __init__(self, reads: list[tuple[AccountRateLimitResult, ...]]) -> None:
        self._reads = iter(reads)

    async def read_active_rate_limits(self) -> tuple[AccountRateLimitResult, ...]:
        return next(self._reads)


class FakeProfileStore:
    def __init__(self, account_ids: tuple[str, ...]) -> None:
        self._account_ids = account_ids

    def profiles(self) -> tuple[Any, ...]:
        return tuple(SimpleNamespace(account_id=item) for item in self._account_ids)


def _rate_limits(*, used_percent: float, resets_at: int) -> dict[str, object]:
    return {
        "rateLimits": {
            "primary": {
                "usedPercent": used_percent,
                "windowDurationMins": 300,
                "resetsAt": resets_at,
            }
        }
    }


def _primary_and_weekly_rate_limits(
    *,
    primary_used_percent: float,
    primary_resets_at: int,
    weekly_used_percent: float,
    weekly_resets_at: int,
) -> dict[str, object]:
    return {
        "rateLimits": {
            "primary": {
                "usedPercent": primary_used_percent,
                "windowDurationMins": 300,
                "resetsAt": primary_resets_at,
            },
            "secondary": {
                "usedPercent": weekly_used_percent,
                "windowDurationMins": 10_080,
                "resetsAt": weekly_resets_at,
            },
        }
    }


class CodexRateLimitMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_notifies_once_when_a_full_window_resets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )

            self.assertFalse(
                await monitor.observe(_rate_limits(used_percent=100, resets_at=1_800_000_000))
            )
            self.assertTrue(
                await monitor.observe(_rate_limits(used_percent=0, resets_at=1_800_018_000))
            )
            self.assertFalse(
                await monitor.observe(_rate_limits(used_percent=0, resets_at=1_800_018_000))
            )

            self.assertEqual(len(sink.messages), 1)
            self.assertIn("has been reset", sink.messages[0])

    async def test_saved_snapshot_suppresses_duplicate_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            first_sink = RecordingSink()
            first_monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=first_sink,
                state_path=state_path,
            )
            await first_monitor.observe(
                _rate_limits(used_percent=100, resets_at=1_800_000_000)
            )
            await first_monitor.observe(
                _rate_limits(used_percent=0, resets_at=1_800_018_000)
            )

            second_sink = RecordingSink()
            second_monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=second_sink,
                state_path=state_path,
            )
            self.assertFalse(
                await second_monitor.observe(
                    _rate_limits(used_percent=0, resets_at=1_800_018_000)
                )
            )
            self.assertEqual(second_sink.messages, [])

    async def test_sends_pre_reset_and_predicted_reset_notifications_once(self) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(_rate_limits(used_percent=100, resets_at=reset_at))

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at - 901):
                self.assertFalse(await monitor._send_due_scheduled_notifications())
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at - 900):
                self.assertTrue(await monitor._send_due_scheduled_notifications())
                self.assertFalse(await monitor._send_due_scheduled_notifications())
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at):
                self.assertTrue(await monitor._send_due_scheduled_notifications())
                self.assertFalse(await monitor._send_due_scheduled_notifications())

            self.assertEqual(len(sink.messages), 2)
            self.assertIn("in 15 minutes", sink.messages[0])
            self.assertIn("is now resetting", sink.messages[1])

    async def test_pre_reset_notification_reports_actual_remaining_minutes(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(_rate_limits(used_percent=80, resets_at=reset_at))

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at - 420):
                self.assertTrue(await monitor._send_due_scheduled_notifications())

            self.assertEqual(len(sink.messages), 1)
            self.assertIn("in 7 minutes", sink.messages[0])

        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(_rate_limits(used_percent=80, resets_at=reset_at))

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at - 30):
                self.assertTrue(await monitor._send_due_scheduled_notifications())

            self.assertEqual(len(sink.messages), 1)
            self.assertIn("in 1 minute.", sink.messages[0])

    async def test_does_not_send_a_reset_notification_more_than_one_hour_late(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + 3_601,
            ):
                await monitor.observe(
                    _rate_limits(used_percent=100, resets_at=reset_at)
                )
                self.assertFalse(
                    await monitor._send_due_scheduled_notifications()
                )
                self.assertFalse(
                    await monitor.observe(
                        _rate_limits(
                            used_percent=0,
                            resets_at=reset_at + 18_000,
                        )
                    )
                )

            self.assertEqual(sink.messages, [])

    async def test_weekly_reset_notification_is_sent_up_to_eighteen_hours_late(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=0,
                    primary_resets_at=reset_at + 18_000,
                    weekly_used_percent=100,
                    weekly_resets_at=reset_at,
                )
            )
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + 64_800,
            ):
                self.assertEqual(
                    monitor._seconds_until_any_scheduled_notification(), 0.0
                )
                self.assertTrue(await monitor._send_due_scheduled_notifications())
                self.assertFalse(await monitor._send_due_scheduled_notifications())

            self.assertEqual(len(sink.messages), 1)
            self.assertIn("weekly usage window", sink.messages[0])

    async def test_weekly_reset_notification_expires_after_eighteen_hours(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=0,
                    primary_resets_at=reset_at + 18_000,
                    weekly_used_percent=100,
                    weekly_resets_at=reset_at,
                )
            )
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + 64_801,
            ):
                self.assertIsNone(
                    monitor._seconds_until_any_scheduled_notification()
                )
                self.assertFalse(await monitor._send_due_scheduled_notifications())
                self.assertFalse(
                    await monitor.observe(
                        _primary_and_weekly_rate_limits(
                            primary_used_percent=0,
                            primary_resets_at=reset_at + 18_000,
                            weekly_used_percent=0,
                            weekly_resets_at=reset_at + 604_800,
                        )
                    )
                )

            self.assertEqual(sink.messages, [])

    async def test_sends_weekly_pre_reset_and_predicted_reset_notifications_once(self) -> None:
        primary_reset_at = 2_000_018_000
        weekly_reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=0,
                    primary_resets_at=primary_reset_at,
                    weekly_used_percent=25,
                    weekly_resets_at=weekly_reset_at,
                )
            )

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=weekly_reset_at - 1_201):
                self.assertFalse(await monitor._send_due_scheduled_notifications())
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=weekly_reset_at - 1_200):
                self.assertTrue(await monitor._send_due_scheduled_notifications())
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=weekly_reset_at):
                self.assertTrue(await monitor._send_due_scheduled_notifications())

            self.assertEqual(len(sink.messages), 2)
            self.assertIn("weekly usage window", sink.messages[0])
            self.assertIn("in 20 minutes", sink.messages[0])
            self.assertIn("weekly usage window", sink.messages[1])
            self.assertIn("is now resetting", sink.messages[1])

    async def test_does_not_schedule_five_hour_reset_when_weekly_is_exhausted(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=100,
                    primary_resets_at=reset_at,
                    weekly_used_percent=100,
                    weekly_resets_at=reset_at + 500_000,
                )
            )

            self.assertIsNone(monitor._seconds_until_scheduled_notification())
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at):
                self.assertFalse(await monitor._send_due_scheduled_notifications())

            self.assertEqual(sink.messages, [])

    async def test_cancels_pending_five_hour_reset_once_weekly_becomes_exhausted(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=100,
                    primary_resets_at=reset_at,
                    weekly_used_percent=25,
                    weekly_resets_at=reset_at + 500_000,
                )
            )
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at - 600):
                self.assertEqual(
                    monitor._seconds_until_scheduled_notification(), 0.0
                )

            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=100,
                    primary_resets_at=reset_at,
                    weekly_used_percent=100,
                    weekly_resets_at=reset_at + 500_000,
                )
            )

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at - 600):
                self.assertIsNone(monitor._seconds_until_scheduled_notification())
                self.assertFalse(await monitor._send_due_scheduled_notifications())
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at):
                self.assertFalse(await monitor._send_due_scheduled_notifications())

            self.assertEqual(sink.messages, [])

    async def test_does_not_send_five_hour_confirmation_while_weekly_is_exhausted(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=100,
                    primary_resets_at=reset_at,
                    weekly_used_percent=100,
                    weekly_resets_at=reset_at + 500_000,
                )
            )
            self.assertFalse(
                await monitor.observe(
                    _primary_and_weekly_rate_limits(
                        primary_used_percent=0,
                        primary_resets_at=reset_at + 18_000,
                        weekly_used_percent=100,
                        weekly_resets_at=reset_at + 500_000,
                    )
                )
            )

            self.assertEqual(sink.messages, [])

    async def test_weekly_notifications_are_unaffected_by_weekly_exhaustion(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=0,
                    primary_resets_at=reset_at + 500_000,
                    weekly_used_percent=100,
                    weekly_resets_at=reset_at,
                )
            )

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at):
                self.assertTrue(await monitor._send_due_scheduled_notifications())

            self.assertEqual(len(sink.messages), 1)
            self.assertIn("weekly usage window", sink.messages[0])

    async def test_partial_payload_without_weekly_respects_stored_weekly_exhaustion(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=100,
                    primary_resets_at=reset_at,
                    weekly_used_percent=100,
                    weekly_resets_at=reset_at + 100_000,
                )
            )

            self.assertTrue(monitor._five_hour_reset_suppressed_by_weekly({}))
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + 20,
            ):
                self.assertIsNone(monitor._seconds_until_confirmation_poll())
                self.assertFalse(
                    await monitor.observe(
                        _rate_limits(used_percent=0, resets_at=reset_at + 18_000)
                    )
                )

            self.assertEqual(sink.messages, [])

    async def test_run_refreshes_active_state_before_due_five_hour_notification(
        self,
    ) -> None:
        five_hour_reset = 2_000_000_000
        weekly_reset = 2_000_500_000
        now_box = [float(five_hour_reset - 1_000)]

        reader = RecordingReader(
            [
                _primary_and_weekly_rate_limits(
                    primary_used_percent=50,
                    primary_resets_at=five_hour_reset,
                    weekly_used_percent=95,
                    weekly_resets_at=weekly_reset,
                ),
                _primary_and_weekly_rate_limits(
                    primary_used_percent=0,
                    primary_resets_at=five_hour_reset + 18_000,
                    weekly_used_percent=100,
                    weekly_resets_at=weekly_reset,
                ),
            ]
        )
        sleep_calls: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleep_calls.append(delay)
            if len(sleep_calls) == 1:
                # Simulate jumping into the 15-minute pre-reset window (or wake from sleep).
                now_box[0] = float(five_hour_reset - 850)
                return
            raise asyncio.CancelledError

        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=reader,
                sink=sink,
                state_path=Path(directory) / "state.json",
                poll_seconds=900.0,
            )

            with (
                patch(
                    "tg_notification.rate_limit_monitor.time.time",
                    side_effect=lambda: now_box[0],
                ),
                patch(
                    "tg_notification.rate_limit_monitor.asyncio.sleep",
                    side_effect=fake_sleep,
                ),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await monitor.run()

            self.assertEqual(reader.read_count, 2)
            self.assertEqual(sink.messages, [])

    async def test_run_polling_loop_skips_pre_notification_refresh_during_cooldown(
        self,
    ) -> None:
        now_box = [1_000.0]
        check_calls = 0
        send_calls = 0
        sleep_calls: list[float] = []

        async def check_once(*, report_limits: bool = False) -> bool:
            nonlocal check_calls
            check_calls += 1
            return False

        async def send_due_notifications() -> bool:
            nonlocal send_calls
            send_calls += 1
            return False

        async def fake_sleep(delay: float) -> None:
            sleep_calls.append(delay)
            if len(sleep_calls) <= 2:
                now_box[0] += 5.0
                return
            raise asyncio.CancelledError

        with (
            patch(
                "tg_notification.rate_limit_monitor.time.time",
                side_effect=lambda: now_box[0],
            ),
            patch(
                "tg_notification.rate_limit_monitor.asyncio.sleep",
                side_effect=fake_sleep,
            ),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await run_polling_loop(
                    poll_seconds=900.0,
                    check_once=check_once,
                    next_notification_delay=lambda: 0.0,
                    next_confirmation_delay=lambda: None,
                    send_due_notifications=send_due_notifications,
                    confirmation_poll_due=lambda: False,
                    mark_confirmation_polled=lambda: None,
                )

        # Startup check runs once; the retry 5s later respects the 30s refresh cooldown.
        self.assertEqual(check_calls, 1)
        self.assertEqual(send_calls, 2)

    async def test_stores_both_windows_in_one_state_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=RecordingSink(),
                state_path=state_path,
            )

            await monitor.observe(
                _primary_and_weekly_rate_limits(
                    primary_used_percent=25,
                    primary_resets_at=2_000_018_000,
                    weekly_used_percent=50,
                    weekly_resets_at=2_000_000_000,
                )
            )

            payload = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(set(payload["windows"]), {"five_hour", "weekly"})

    async def test_keeps_rate_limit_state_and_notifications_per_account(self) -> None:
        first_reset = 2_000_000_000
        second_reset = first_reset + 18_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = MultiAccountCodexRateLimitMonitor(
                RecordingAccountReader(
                    [
                        (
                            AccountRateLimitResult(
                                "account-alpha-12345",
                                _rate_limits(used_percent=100, resets_at=first_reset),
                            ),
                            AccountRateLimitResult(
                                "account-beta-67890",
                                _rate_limits(used_percent=100, resets_at=first_reset),
                            ),
                        ),
                        (
                            AccountRateLimitResult(
                                "account-alpha-12345",
                                _rate_limits(used_percent=0, resets_at=second_reset),
                                "alpha@example.com",
                            ),
                            AccountRateLimitResult(
                                "account-beta-67890",
                                _rate_limits(used_percent=0, resets_at=second_reset),
                                "beta@example.com",
                            ),
                        ),
                    ]
                ),
                sink,
                state_path=Path(directory) / "state.json",
            )

            self.assertFalse(await monitor.check_once())
            self.assertTrue(await monitor.check_once())

            self.assertEqual(len(sink.messages), 2)
            self.assertIn("Account alpha@example.com", sink.messages[0])
            self.assertIn("Account beta@example.com", sink.messages[1])
            payload = json.loads((Path(directory) / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(
                set(payload["accounts"]),
                {"account-alpha-12345", "account-beta-67890"},
            )
            for account_payload in payload["accounts"].values():
                self.assertIsInstance(account_payload["last_polled_at"], str)
                datetime.fromisoformat(account_payload["last_polled_at"])
            self.assertEqual(
                {payload["accounts"][key]["email"] for key in payload["accounts"]},
                {"alpha@example.com", "beta@example.com"},
            )

    async def test_polls_only_active_account_but_keeps_timers_for_saved_accounts(
        self,
    ) -> None:
        active_reset = 2_000_000_000
        inactive_reset = 1_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "accounts": {
                            "account-inactive": {
                                "windows": {
                                    "five_hour": {
                                        "limit_id": "codex",
                                        "used_percent": 100,
                                        "window_duration_minutes": 300,
                                        "resets_at": inactive_reset,
                                        "last_reset_notified_at": None,
                                        "last_pre_reset_notified_at": None,
                                        "last_reset_confirmation_polled_at": None,
                                    }
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            sink = RecordingSink()
            monitor = MultiAccountCodexRateLimitMonitor(
                RecordingAccountReader(
                    [
                        (
                            AccountRateLimitResult(
                                "account-active",
                                _rate_limits(used_percent=50, resets_at=active_reset),
                            ),
                        ),
                    ]
                ),
                sink,
                state_path=state_path,
                profile_store=FakeProfileStore(("account-active", "account-inactive")),
            )

            await monitor.check_once()

            self.assertEqual(set(monitor._monitors), {"account-active", "account-inactive"})
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=inactive_reset + 3_600,
            ):
                for saved_monitor in monitor._monitors.values():
                    await saved_monitor._send_due_scheduled_notifications()
            self.assertEqual(len(sink.messages), 1)
            self.assertIn("Account account-…", sink.messages[0])
            payload = json.loads(state_path.read_text(encoding="utf-8"))
            notified = payload["accounts"]["account-inactive"]["windows"]["five_hour"][
                "last_reset_notified_at"
            ]
            self.assertEqual(
                int(datetime.fromisoformat(notified).timestamp()), inactive_reset
            )

    async def test_uses_saved_account_email_for_notifications_after_restart(self) -> None:
        reset_at = 1_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "accounts": {
                            "account-inactive": {
                                "email": "inactive@example.com",
                                "windows": {
                                    "five_hour": {
                                        "limit_id": "codex",
                                        "used_percent": 100,
                                        "window_duration_minutes": 300,
                                        "resets_at": reset_at,
                                        "last_reset_notified_at": None,
                                        "last_pre_reset_notified_at": None,
                                        "last_reset_confirmation_polled_at": None,
                                    }
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            sink = RecordingSink()
            monitor = MultiAccountCodexRateLimitMonitor(
                RecordingAccountReader([]),
                sink,
                state_path=state_path,
                profile_store=FakeProfileStore(("account-inactive",)),
            )

            monitor._ensure_saved_account_monitors()
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + 3_600,
            ):
                await monitor._monitor_for(
                    "account-inactive"
                )._send_due_scheduled_notifications()

            self.assertEqual(len(sink.messages), 1)
            self.assertIn("Account inactive@example.com", sink.messages[0])

    async def test_reads_legacy_epoch_timestamp_state(self) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "accounts": {
                            "account-alpha-12345": {
                                "windows": {
                                    "five_hour": {
                                        "limit_id": "codex",
                                        "used_percent": 100,
                                        "window_duration_minutes": 300,
                                        "resets_at": reset_at,
                                        "last_reset_notified_at": reset_at,
                                        "last_pre_reset_notified_at": None,
                                        "last_reset_confirmation_polled_at": None,
                                    }
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            monitor = MultiAccountCodexRateLimitMonitor(
                RecordingAccountReader([]),
                RecordingSink(),
                state_path=state_path,
            )
            window_monitor = monitor._monitor_for("account-alpha-12345")
            snapshot, last_reset_notified, _, _ = window_monitor._state.load()
            self.assertEqual(snapshot.used_percent, 100)
            self.assertEqual(snapshot.resets_at, reset_at)
            self.assertEqual(last_reset_notified, reset_at)

    async def test_last_polled_at_only_changes_on_real_polls(self) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            monitor = MultiAccountCodexRateLimitMonitor(
                RecordingAccountReader(
                    [
                        (
                            AccountRateLimitResult(
                                "account-alpha-12345",
                                _rate_limits(used_percent=100, resets_at=reset_at),
                            ),
                        )
                    ]
                ),
                RecordingSink(),
                state_path=Path(directory) / "state.json",
            )
            await monitor.check_once()
            state_path = Path(directory) / "state.json"
            payload = json.loads(state_path.read_text(encoding="utf-8"))
            polled_at = payload["accounts"]["account-alpha-12345"]["last_polled_at"]

            with patch(
                "tg_notification.rate_limit_monitor.time.time", return_value=reset_at - 1
            ):
                await monitor._monitor_for(
                    "account-alpha-12345"
                )._send_due_scheduled_notifications()

            payload = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["accounts"]["account-alpha-12345"]["last_polled_at"],
                polled_at,
            )

    async def test_predicted_reset_prevents_duplicate_after_following_poll(self) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(_rate_limits(used_percent=100, resets_at=reset_at))
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at):
                await monitor._send_due_scheduled_notifications()

            self.assertFalse(
                await monitor.observe(
                    _rate_limits(used_percent=0, resets_at=reset_at + 18_000)
                )
            )
            self.assertEqual(len(sink.messages), 1)

    async def test_schedules_one_confirmation_poll_after_predicted_reset(self) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=RecordingSink(),
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(_rate_limits(used_percent=100, resets_at=reset_at))
            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at):
                await monitor._send_due_scheduled_notifications()
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + 15,
            ):
                self.assertTrue(monitor._reset_confirmation_poll_due())
                self.assertEqual(monitor._seconds_until_confirmation_poll(), 0.0)

    async def test_confirmation_poll_does_not_suppress_the_next_reset_poll(self) -> None:
        first_reset_at = 2_000_000_000
        second_reset_at = first_reset_at + 18_000
        with tempfile.TemporaryDirectory() as directory:
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=RecordingSink(),
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(
                _rate_limits(used_percent=100, resets_at=first_reset_at)
            )
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=first_reset_at,
            ):
                await monitor._send_due_scheduled_notifications()
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=first_reset_at + 15,
            ):
                monitor._mark_reset_confirmation_polled()
            await monitor.observe(
                _rate_limits(used_percent=50, resets_at=second_reset_at)
            )
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=second_reset_at,
            ):
                await monitor._send_due_scheduled_notifications()
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=second_reset_at + 15,
            ):
                self.assertTrue(monitor._reset_confirmation_poll_due())

    async def test_unused_window_does_not_schedule_reset_work(self) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            unused_window = _rate_limits(used_percent=0, resets_at=reset_at)
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([unused_window, unused_window]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.check_once(report_limits=True)
            await monitor.check_once()

            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at - 300,
            ):
                self.assertIsNone(monitor._seconds_until_scheduled_notification())
                self.assertFalse(await monitor._send_due_scheduled_notifications())
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + 15,
            ):
                self.assertIsNone(monitor._seconds_until_confirmation_poll())
                self.assertFalse(monitor._reset_confirmation_poll_due())

            self.assertEqual(sink.messages, [])

    async def test_check_once_reads_one_fresh_snapshot(self) -> None:
        payload = _rate_limits(used_percent=75, resets_at=1_800_000_000)
        reader = RecordingReader([payload])
        with tempfile.TemporaryDirectory() as directory:
            monitor = CodexRateLimitMonitor(
                reader=reader,
                sink=RecordingSink(),
                state_path=Path(directory) / "state.json",
            )

            self.assertFalse(await monitor.check_once())
            self.assertEqual(reader.read_count, 1)

    async def test_first_check_reports_primary_and_weekly_windows(self) -> None:
        payload = {
            "rateLimits": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": 25,
                    "windowDurationMins": 300,
                    "resetsAt": 1_800_000_000,
                },
                "secondary": {
                    "usedPercent": 50,
                    "windowDurationMins": 10_080,
                    "resetsAt": 1_800_604_800,
                },
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([payload]),
                sink=RecordingSink(),
                state_path=Path(directory) / "state.json",
            )
            with patch("tg_notification.codex_monitor.LOGGER.info") as info:
                await monitor.check_once(report_limits=True)

        report = info.call_args.args[1]
        self.assertIn("5-hour window", report)
        self.assertIn("Weekly window", report)

    async def test_telegram_error_keeps_notification_pending_with_retry_cooldown(
        self,
    ) -> None:
        reset_at = 2_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            sink = FlakySink(message="network down")
            monitor = CodexRateLimitMonitor(
                reader=RecordingReader([]),
                sink=sink,
                state_path=Path(directory) / "state.json",
            )
            await monitor.observe(_rate_limits(used_percent=100, resets_at=reset_at))

            with (
                patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at),
                self.assertLogs("tg_notification.codex_monitor", level="WARNING"),
            ):
                self.assertFalse(await monitor._send_due_scheduled_notifications())
                self.assertEqual(
                    monitor._seconds_until_scheduled_notification(),
                    NOTIFICATION_RETRY_SECONDS,
                )

            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + NOTIFICATION_RETRY_SECONDS,
            ):
                self.assertTrue(await monitor._send_due_scheduled_notifications())
            self.assertEqual(sink.calls, 2)


if __name__ == "__main__":
    unittest.main()

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notification_fakes import FlakySink, RecordingSink
from tg_notification.errors import GeminiAuthRequiredError, GeminiUsageError
from tg_notification.gemini_monitor import (
    AUTH_REQUIRED_NOTIFIED_KEY,
    CONSECUTIVE_ERRORS_KEY,
    ERROR_ALERT_NOTIFIED_KEY,
    GeminiRateLimitMonitor,
    MultiAccountGeminiRateLimitMonitor,
)
from tg_notification.rate_limits import AccountRateLimitResult


class StaticReader:
    def __init__(self, payloads: list[dict[str, object]]) -> None:
        self._payloads = iter(payloads)

    async def read_rate_limits(self) -> dict[str, object]:
        return next(self._payloads)


class FailingReader:
    async def read_rate_limits(self) -> dict[str, object]:
        raise GeminiUsageError("agy unavailable")


class AuthRequiredReader:
    def __init__(self, outcomes: list[dict[str, object] | Exception]) -> None:
        self._outcomes = iter(outcomes)

    async def read_rate_limits(self) -> dict[str, object]:
        outcome = next(self._outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _gemini_payload(
    *,
    five_hour_used: float,
    five_hour_resets_at: int,
    weekly_used: float,
    weekly_resets_at: int,
) -> dict[str, object]:
    return {
        "rateLimits": {
            "limitId": "gemini",
            "primary": {
                "usedPercent": five_hour_used,
                "windowDurationMins": 300,
                "resetsAt": five_hour_resets_at,
            },
            "secondary": {
                "usedPercent": weekly_used,
                "windowDurationMins": 10_080,
                "resetsAt": weekly_resets_at,
            },
        }
    }


class GeminiRateLimitMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_gemini_branded_pre_reset_and_reset_notifications(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = GeminiRateLimitMonitor(
                reader=StaticReader([]),
                sink=sink,
                state_path=Path(directory) / "gemini-state.json",
            )
            five_hour_reset = 1_800_000_000
            weekly_reset = 1_800_500_000

            await monitor.observe(
                _gemini_payload(
                    five_hour_used=40.0,
                    five_hour_resets_at=five_hour_reset,
                    weekly_used=15.0,
                    weekly_resets_at=weekly_reset,
                )
            )

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=five_hour_reset - 300):
                self.assertTrue(await monitor._send_due_scheduled_notifications())

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=five_hour_reset + 5):
                self.assertTrue(await monitor._send_due_scheduled_notifications())

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=weekly_reset - 600):
                self.assertTrue(await monitor._send_due_scheduled_notifications())

            self.assertEqual(len(sink.messages), 3)
            self.assertTrue(sink.messages[0].startswith("Gemini Usage\n\n"))
            self.assertIn("5-hour usage window for Gemini Models", sink.messages[0])
            self.assertIn("in 5 minutes", sink.messages[0])
            self.assertIn("5-hour usage window for Gemini Models is now resetting", sink.messages[1])
            self.assertIn("weekly usage window for Gemini Models", sink.messages[2])
            self.assertIn("in 10 minutes", sink.messages[2])

    async def test_suppresses_five_hour_notification_while_weekly_is_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = GeminiRateLimitMonitor(
                reader=StaticReader([]),
                sink=sink,
                state_path=Path(directory) / "gemini-state.json",
            )
            five_hour_reset = 1_800_000_000
            weekly_reset = 1_800_500_000

            await monitor.observe(
                _gemini_payload(
                    five_hour_used=100.0,
                    five_hour_resets_at=five_hour_reset,
                    weekly_used=100.0,
                    weekly_resets_at=weekly_reset,
                )
            )

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=five_hour_reset + 5):
                self.assertFalse(await monitor._send_due_scheduled_notifications())
            self.assertEqual(sink.messages, [])

    async def test_check_once_logs_warning_and_returns_false_on_cli_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = GeminiRateLimitMonitor(
                reader=FailingReader(),
                sink=sink,
                state_path=Path(directory) / "gemini-state.json",
            )

            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING") as logs:
                result = await monitor.check_once(report_limits=True)

            self.assertFalse(result)
            self.assertEqual(sink.messages, [])
            self.assertTrue(any("agy unavailable" in line for line in logs.output))

    async def test_check_once_notifies_once_on_auth_required_and_resets_after_recovery(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "gemini-state.json"
            sink = RecordingSink()
            auth_error = GeminiAuthRequiredError(
                "Antigravity CLI (agy) requires signing in again (OAuth)."
            )
            monitor = GeminiRateLimitMonitor(
                reader=AuthRequiredReader(
                    [
                        auth_error,
                        auth_error,
                        _gemini_payload(
                            five_hour_used=10.0,
                            five_hour_resets_at=1_800_000_000,
                            weekly_used=20.0,
                            weekly_resets_at=1_800_500_000,
                        ),
                        auth_error,
                    ]
                ),
                sink=sink,
                state_path=state_path,
            )

            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING") as logs:
                self.assertTrue(await monitor.check_once())
                self.assertFalse(await monitor.check_once())

            self.assertEqual(len(sink.messages), 1)
            self.assertIn("Antigravity CLI (agy)", sink.messages[0])
            self.assertTrue(any("Gemini usage query failed" in line for line in logs.output))

            # Marker survives restart and suppresses duplicates.
            restarted_sink = RecordingSink()
            restarted_monitor = GeminiRateLimitMonitor(
                reader=AuthRequiredReader([auth_error]),
                sink=restarted_sink,
                state_path=state_path,
            )
            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING"):
                self.assertFalse(await restarted_monitor.check_once())
            self.assertEqual(restarted_sink.messages, [])

            # Successful poll clears the marker so a future logout notifies again.
            with self.assertLogs("tg_notification.gemini_monitor", level="INFO") as recovery_logs:
                await monitor.check_once()
            self.assertTrue(
                any("recovered successfully" in line for line in recovery_logs.output)
            )
            self.assertTrue(
                any("Initial Gemini usage status" in line for line in recovery_logs.output)
            )
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn(AUTH_REQUIRED_NOTIFIED_KEY, persisted)
            self.assertIn("last_polled_at", persisted)

            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING"):
                self.assertTrue(await monitor.check_once())
            self.assertEqual(len(sink.messages), 2)

    async def test_pauses_stale_notifications_while_auth_is_required(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "gemini-state.json"
            sink = RecordingSink()
            reset_at = 1_800_000_000
            auth_error = GeminiAuthRequiredError("re-auth needed")
            monitor = GeminiRateLimitMonitor(
                reader=AuthRequiredReader(
                    [
                        _gemini_payload(
                            five_hour_used=100.0,
                            five_hour_resets_at=reset_at,
                            weekly_used=20.0,
                            weekly_resets_at=reset_at + 500_000,
                        ),
                        auth_error,
                    ]
                ),
                sink=sink,
                state_path=state_path,
            )

            await monitor.check_once()
            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING"):
                self.assertTrue(await monitor.check_once())
            self.assertEqual(len(sink.messages), 1)

            with patch("tg_notification.rate_limit_monitor.time.time", return_value=reset_at + 5):
                self.assertIsNone(monitor._seconds_until_any_scheduled_notification())
                self.assertFalse(await monitor._send_due_scheduled_notifications())
            self.assertEqual(len(sink.messages), 1)

    async def test_alerts_once_after_consecutive_usage_errors_and_clears_on_recovery(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "gemini-state.json"
            sink = RecordingSink()
            usage_error = GeminiUsageError("HTTP 500")
            monitor = GeminiRateLimitMonitor(
                reader=AuthRequiredReader(
                    [
                        usage_error,
                        usage_error,
                        usage_error,
                        _gemini_payload(
                            five_hour_used=15.0,
                            five_hour_resets_at=1_800_000_000,
                            weekly_used=25.0,
                            weekly_resets_at=1_800_500_000,
                        ),
                    ]
                ),
                sink=sink,
                state_path=state_path,
                error_alert_threshold=2,
            )

            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING"):
                self.assertFalse(await monitor.check_once())
                self.assertTrue(await monitor.check_once())
                self.assertFalse(await monitor.check_once())

            self.assertEqual(len(sink.messages), 1)
            self.assertIn("failed 2 consecutive times", sink.messages[0])
            self.assertIn("HTTP 500", sink.messages[0])

            persisted_during = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted_during[CONSECUTIVE_ERRORS_KEY], 3)
            self.assertIn(ERROR_ALERT_NOTIFIED_KEY, persisted_during)

            with self.assertLogs("tg_notification.gemini_monitor", level="INFO"):
                await monitor.check_once()

            persisted_after = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn(CONSECUTIVE_ERRORS_KEY, persisted_after)
            self.assertNotIn(ERROR_ALERT_NOTIFIED_KEY, persisted_after)

    async def test_telegram_failure_does_not_mark_auth_alert_as_sent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "gemini-state.json"
            sink = FlakySink(message="temporary outage")
            auth_error = GeminiAuthRequiredError("re-auth needed")
            monitor = GeminiRateLimitMonitor(
                reader=AuthRequiredReader([auth_error, auth_error]),
                sink=sink,
                state_path=state_path,
            )

            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING"):
                self.assertFalse(await monitor.check_once())
            self.assertNotIn(AUTH_REQUIRED_NOTIFIED_KEY, monitor._state.load_document())

            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING"):
                self.assertTrue(await monitor.check_once())
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(AUTH_REQUIRED_NOTIFIED_KEY, persisted)
            self.assertEqual(sink.calls, 2)


class MultiAccountGeminiRateLimitMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_refreshes_active_account_and_suppresses_five_hour_pre_reset_when_weekly_exhausted(
        self,
    ) -> None:
        class SequenceAccountReader:
            def __init__(
                self, outcomes: list[tuple[AccountRateLimitResult, ...]]
            ) -> None:
                self._outcomes = iter(outcomes)
                self.calls = 0

            async def read_rate_limits(self) -> dict[str, object]:
                raise AssertionError("read_active_rate_limits should be used")

            async def read_active_rate_limits(
                self,
            ) -> tuple[AccountRateLimitResult, ...]:
                self.calls += 1
                return next(self._outcomes)

        five_hour_reset = 1_800_000_000
        weekly_reset = 1_800_500_000
        now_box = [float(five_hour_reset - 1_000)]
        reader = SequenceAccountReader(
            [
                (
                    AccountRateLimitResult(
                        "alpha@example.com",
                        _gemini_payload(
                            five_hour_used=40.0,
                            five_hour_resets_at=five_hour_reset,
                            weekly_used=95.0,
                            weekly_resets_at=weekly_reset,
                        ),
                        "alpha@example.com",
                    ),
                ),
                (
                    AccountRateLimitResult(
                        "alpha@example.com",
                        {
                            "rateLimits": {
                                "limitId": "gemini",
                                "primary": {
                                    "usedPercent": 0.0,
                                    "windowDurationMins": 300,
                                },
                                "secondary": {
                                    "usedPercent": 100.0,
                                    "windowDurationMins": 10_080,
                                    "resetsAt": weekly_reset,
                                },
                            }
                        },
                        "alpha@example.com",
                    ),
                ),
            ]
        )
        sleep_calls: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleep_calls.append(delay)
            if len(sleep_calls) == 1:
                now_box[0] = float(five_hour_reset - 850)
                return
            raise asyncio.CancelledError

        with tempfile.TemporaryDirectory() as directory:
            sink = RecordingSink()
            monitor = MultiAccountGeminiRateLimitMonitor(
                reader=reader,
                sink=sink,
                state_path=Path(directory) / "gemini-state.json",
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

            self.assertEqual(reader.calls, 2)
            self.assertEqual(sink.messages, [])

    async def test_isolates_accounts_in_json_and_messages_without_false_reset(
        self,
    ) -> None:
        class SequenceAccountReader:
            def __init__(
                self, outcomes: list[tuple[AccountRateLimitResult, ...] | Exception]
            ) -> None:
                self._outcomes = iter(outcomes)

            async def read_rate_limits(self) -> dict[str, object]:
                raise AssertionError("read_active_rate_limits should be used")

            async def read_active_rate_limits(
                self,
            ) -> tuple[AccountRateLimitResult, ...]:
                outcome = next(self._outcomes)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        alpha_reset = 1_800_000_000
        beta_reset = 1_800_010_000
        weekly_reset = 1_800_500_000
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "gemini-state.json"
            sink = RecordingSink()
            reader = SequenceAccountReader(
                [
                    (
                        AccountRateLimitResult(
                            "alpha@example.com",
                            _gemini_payload(
                                five_hour_used=100.0,
                                five_hour_resets_at=alpha_reset,
                                weekly_used=30.0,
                                weekly_resets_at=weekly_reset,
                            ),
                            "alpha@example.com",
                        ),
                    ),
                    (
                        AccountRateLimitResult(
                            "beta@example.com",
                            _gemini_payload(
                                five_hour_used=20.0,
                                five_hour_resets_at=beta_reset,
                                weekly_used=10.0,
                                weekly_resets_at=weekly_reset + 100_000,
                            ),
                            "beta@example.com",
                        ),
                    ),
                ]
            )
            monitor = MultiAccountGeminiRateLimitMonitor(
                reader=reader,
                sink=sink,
                state_path=state_path,
            )

            with self.assertLogs("tg_notification.gemini_monitor", level="INFO") as logs:
                self.assertFalse(await monitor.check_once(report_limits=True))
            self.assertTrue(
                any("alpha@example.com" in line for line in logs.output)
            )
            # Switching from alpha (100%) to beta (20%) must NOT emit a reset alert.
            self.assertFalse(await monitor.check_once())
            self.assertEqual(sink.messages, [])

            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                set(persisted["accounts"]),
                {"alpha@example.com", "beta@example.com"},
            )
            self.assertEqual(
                persisted["accounts"]["alpha@example.com"]["email"],
                "alpha@example.com",
            )
            self.assertIn(
                "last_polled_at", persisted["accounts"]["alpha@example.com"]
            )
            self.assertEqual(
                persisted["accounts"]["beta@example.com"]["email"],
                "beta@example.com",
            )

            # After restart, saved account alpha still sends its labeled pre-reset alert.
            restarted_sink = RecordingSink()
            restarted = MultiAccountGeminiRateLimitMonitor(
                reader=SequenceAccountReader([]),
                sink=restarted_sink,
                state_path=state_path,
            )
            restarted._ensure_saved_account_monitors()
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=alpha_reset - 600,
            ):
                self.assertTrue(await restarted._send_due_notifications())

            self.assertEqual(len(restarted_sink.messages), 1)
            self.assertTrue(
                restarted_sink.messages[0].startswith(
                    "Gemini Usage – Account alpha@example.com\n\n"
                )
            )
            self.assertIn("in 10 minutes", restarted_sink.messages[0])

    async def test_multi_account_pauses_all_accounts_while_auth_required(
        self,
    ) -> None:
        class SequenceAccountReader:
            def __init__(
                self, outcomes: list[tuple[AccountRateLimitResult, ...] | Exception]
            ) -> None:
                self._outcomes = iter(outcomes)

            async def read_rate_limits(self) -> dict[str, object]:
                raise AssertionError("read_active_rate_limits should be used")

            async def read_active_rate_limits(
                self,
            ) -> tuple[AccountRateLimitResult, ...]:
                outcome = next(self._outcomes)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        reset_at = 1_800_000_000
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "gemini-state.json"
            sink = RecordingSink()
            monitor = MultiAccountGeminiRateLimitMonitor(
                reader=SequenceAccountReader(
                    [
                        (
                            AccountRateLimitResult(
                                "alpha@example.com",
                                _gemini_payload(
                                    five_hour_used=100.0,
                                    five_hour_resets_at=reset_at,
                                    weekly_used=30.0,
                                    weekly_resets_at=reset_at + 500_000,
                                ),
                                "alpha@example.com",
                            ),
                        ),
                        GeminiAuthRequiredError("re-auth needed"),
                    ]
                ),
                sink=sink,
                state_path=state_path,
            )
            await monitor.check_once()
            with self.assertLogs("tg_notification.gemini_monitor", level="WARNING"):
                self.assertTrue(await monitor.check_once())
            self.assertEqual(len(sink.messages), 1)
            with patch(
                "tg_notification.rate_limit_monitor.time.time",
                return_value=reset_at + 5,
            ):
                self.assertIsNone(monitor._next_notification_delay())
                self.assertFalse(await monitor._send_due_notifications())
            self.assertEqual(len(sink.messages), 1)


if __name__ == "__main__":
    unittest.main()

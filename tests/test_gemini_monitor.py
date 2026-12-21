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
)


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
            self.assertTrue(sink.messages[0].startswith("Gemini-Nutzung\n\n"))
            self.assertIn("5-Stunden-Nutzungsfenster von Gemini Models", sink.messages[0])
            self.assertIn("in 5 Minuten", sink.messages[0])
            self.assertIn("5-Stunden-Nutzungsfenster von Gemini Models wird jetzt", sink.messages[1])
            self.assertIn("Wochen-Nutzungsfenster von Gemini Models", sink.messages[2])
            self.assertIn("in 10 Minuten", sink.messages[2])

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
                "Antigravity-CLI (agy) erfordert eine erneute Anmeldung (OAuth)."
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
            self.assertIn("Anmeldung bei der Antigravity-CLI", sink.messages[0])
            self.assertTrue(any("Anmeldung" in line for line in logs.output))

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
                any("wiederhergestellt" in line for line in recovery_logs.output)
            )
            self.assertTrue(
                any("Gemini-Nutzungsstand beim Start" in line for line in recovery_logs.output)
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
            self.assertIn("2× in Folge fehlgeschlagen", sink.messages[0])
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


if __name__ == "__main__":
    unittest.main()

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tg_api.errors import TelegramApiError
from tg_notification.errors import XFeedError
from tg_notification.x_posts import XPost
from tg_notification.x_announcement_ai_reset import (
    MAX_SEEN_IDS_PER_ACCOUNT,
    RETRY_NOT_BEFORE_KEY,
    XAnnouncementAiResetMonitor,
    _AccountCursor,
    format_reset_notification,
)


class FakeXReader:
    def __init__(
        self, responses: dict[str, tuple[XPost, ...] | Exception | list[tuple[XPost, ...] | Exception]]
    ) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def fetch_posts(self, handle: str) -> tuple[XPost, ...]:
        self.calls.append(handle)
        result = self.responses[handle]
        if isinstance(result, list):
            result = result.pop(0) if len(result) > 1 else result[0]
        if isinstance(result, Exception):
            raise result
        return result


class FakeSink:
    def __init__(self, *, fail_times: int = 0) -> None:
        self.messages: list[str] = []
        self.fail_times = fail_times

    async def send_text(self, text: str) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise TelegramApiError("temporary failure")
        self.messages.append(text)


def _post(
    post_id: str,
    text: str,
    *,
    handle: str = "thsottiaux",
    minute: int = 0,
) -> XPost:
    return XPost(
        id=post_id,
        handle=handle,
        text=text,
        url=f"https://x.com/{handle}/status/{post_id}",
        published_at=datetime(2026, 12, 22, 16, minute, tzinfo=timezone.utc),
    )


class XAnnouncementAiResetMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_poll_seeds_baseline_without_notifying_old_resets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "x-announcement-ai-reset.json"
            reader = FakeXReader(
                {
                    "thsottiaux": (
                        _post("100", "We just reset all Codex rate limits!", minute=0),
                    )
                }
            )
            sink = FakeSink()
            monitor = XAnnouncementAiResetMonitor(
                reader, sink, state_path=state_path, handles=("thsottiaux",)
            )

            notified = await monitor.check_once()

            self.assertFalse(notified)
            self.assertEqual(sink.messages, [])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["accounts"]["thsottiaux"]["last_seen_id"], "100")

    async def test_sends_notification_for_new_reset_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "x-announcement-ai-reset.json"
            reader = FakeXReader(
                {"thsottiaux": (_post("100", "Older post", minute=0),)}
            )
            sink = FakeSink()
            monitor = XAnnouncementAiResetMonitor(
                reader, sink, state_path=state_path, handles=("thsottiaux",)
            )
            await monitor.check_once()

            reader.responses["thsottiaux"] = (
                _post("100", "Older post", minute=0),
                _post("101", "New feature launch!", minute=5),
                _post("102", "We just reset all Codex usage limits!", minute=10),
            )
            self.assertTrue(await monitor.check_once())
            self.assertEqual(len(sink.messages), 1)
            self.assertIn("Codex", sink.messages[0])
            self.assertIn("@thsottiaux", sink.messages[0])
            self.assertIn("https://x.com/thsottiaux/status/102", sink.messages[0])

            # Second poll with the same posts must not duplicate the notification.
            self.assertFalse(await monitor.check_once())
            self.assertEqual(len(sink.messages), 1)

    async def test_retries_unsent_reset_after_telegram_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "x-announcement-ai-reset.json"
            reader = FakeXReader({"_mohansolo": (_post("10", "Hi", handle="_mohansolo"),)})
            sink = FakeSink(fail_times=1)
            monitor = XAnnouncementAiResetMonitor(
                reader, sink, state_path=state_path, handles=("_mohansolo",)
            )
            await monitor.check_once()

            reader.responses["_mohansolo"] = (
                _post("10", "Hi", handle="_mohansolo"),
                _post(
                    "11",
                    "Global quota reset for all Antigravity users!",
                    handle="_mohansolo",
                    minute=5,
                ),
            )

            with self.assertLogs("tg_notification.x_announcement_ai_reset", level="WARNING"):
                self.assertFalse(await monitor.check_once())
            self.assertEqual(sink.messages, [])

            # Next poll retries post 11 and succeeds.
            self.assertTrue(await monitor.check_once())
            self.assertEqual(len(sink.messages), 1)
            self.assertIn("Antigravity", sink.messages[0])

    async def test_sends_single_alert_after_repeated_total_failures_and_recovers(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "x-announcement-ai-reset.json"
            reader = FakeXReader({"thsottiaux": XFeedError("HTTP 429")})
            sink = FakeSink()
            monitor = XAnnouncementAiResetMonitor(
                reader,
                sink,
                state_path=state_path,
                handles=("thsottiaux",),
                error_alert_threshold=2,
                retry_delay_seconds=0.0,
            )

            with self.assertLogs("tg_notification.x_announcement_ai_reset", level="WARNING"):
                await monitor.check_once()
                self.assertEqual(sink.messages, [])
                await monitor.check_once()
                self.assertEqual(len(sink.messages), 1)
                self.assertIn("2 consecutive times", sink.messages[0])
                # Third consecutive failure does not spam another alert.
                await monitor.check_once()
                self.assertEqual(len(sink.messages), 1)

            reader.responses["thsottiaux"] = (_post("50", "Recovered"),)
            with self.assertLogs("tg_notification.x_announcement_ai_reset", level="INFO"):
                await monitor.check_once()
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("consecutive_errors", saved)
            self.assertNotIn("error_alert_notified_at", saved)
            self.assertNotIn("last_error", saved)
            self.assertNotIn("last_error", saved["accounts"]["thsottiaux"])

    async def test_stops_cycle_and_persists_retry_not_before_on_http_429(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "x-announcement-ai-reset.json"
            reader = FakeXReader(
                {
                    "thsottiaux": XFeedError(
                        "HTTP 429", status_code=429, retry_after_seconds=600.0
                    ),
                    "_mohansolo": (_post("1", "Hi", handle="_mohansolo"),),
                }
            )
            sink = FakeSink()
            monitor = XAnnouncementAiResetMonitor(
                reader,
                sink,
                state_path=state_path,
                handles=("thsottiaux", "_mohansolo"),
                request_spacing_seconds=0.0,
            )

            now = datetime(2026, 12, 22, 17, 0, 30, tzinfo=timezone.utc).timestamp()
            with patch(
                "tg_notification.x_announcement_ai_reset.time.time", return_value=now
            ), self.assertLogs(
                "tg_notification.x_announcement_ai_reset", level="WARNING"
            ):
                await monitor.check_once()

            self.assertEqual(reader.calls, ["thsottiaux"])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(RETRY_NOT_BEFORE_KEY, saved)
            self.assertEqual(saved["accounts"]["thsottiaux"]["consecutive_errors"], 1)
            self.assertEqual(saved["accounts"]["thsottiaux"]["last_error"], "HTTP 429")
            self.assertEqual(saved["last_error"], "HTTP 429")

            # Subsequent timer tick before retry_not_before skips all HTTP calls.
            reader.calls.clear()
            with patch(
                "tg_notification.x_announcement_ai_reset.time.time",
                return_value=now + 300.0,
            ), self.assertLogs(
                "tg_notification.x_announcement_ai_reset", level="INFO"
            ):
                self.assertFalse(await monitor.check_once())
            self.assertEqual(reader.calls, [])

            # Once retry_not_before expires, polling resumes and clears the marker.
            reader.responses["thsottiaux"] = (_post("1", "Recovered"),)
            with patch(
                "tg_notification.x_announcement_ai_reset.time.time",
                return_value=now + 601.0,
            ), self.assertLogs(
                "tg_notification.x_announcement_ai_reset", level="INFO"
            ):
                await monitor.check_once()
            self.assertEqual(reader.calls, ["thsottiaux", "_mohansolo"])
            recovered = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn(RETRY_NOT_BEFORE_KEY, recovered)

    def test_account_cursor_bounds_and_keeps_highest_numeric_ids(self) -> None:
        cursor = _AccountCursor.from_entry({})
        for idx in range(MAX_SEEN_IDS_PER_ACCOUNT + 10):
            cursor.record(str(idx))

        self.assertEqual(len(cursor.seen_ids), MAX_SEEN_IDS_PER_ACCOUNT)
        self.assertEqual(cursor.last_seen_id, str(MAX_SEEN_IDS_PER_ACCOUNT + 9))
        self.assertTrue(cursor.has_seen("0"))
        self.assertFalse(cursor.has_seen(str(MAX_SEEN_IDS_PER_ACCOUNT + 10)))

    async def test_retries_once_in_same_cycle_on_transient_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "x-announcement-ai-reset.json"
            reader = FakeXReader(
                {
                    "thsottiaux": [
                        XFeedError("HTTP 503", status_code=503),
                        (_post("10", "Ok"),),
                    ]
                }
            )
            sink = FakeSink()
            monitor = XAnnouncementAiResetMonitor(
                reader,
                sink,
                state_path=state_path,
                handles=("thsottiaux",),
                retry_delay_seconds=0.0,
            )

            with self.assertLogs(
                "tg_notification.x_announcement_ai_reset", level="WARNING"
            ):
                await monitor.check_once()

            self.assertEqual(reader.calls, ["thsottiaux", "thsottiaux"])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("consecutive_errors", saved)
            self.assertNotIn("last_error", saved["accounts"]["thsottiaux"])

    async def test_does_not_retry_permanent_404_in_same_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "x-announcement-ai-reset.json"
            reader = FakeXReader(
                {"thsottiaux": XFeedError("HTTP 404", status_code=404)}
            )
            sink = FakeSink()
            monitor = XAnnouncementAiResetMonitor(
                reader,
                sink,
                state_path=state_path,
                handles=("thsottiaux",),
                retry_delay_seconds=0.0,
            )

            with self.assertLogs(
                "tg_notification.x_announcement_ai_reset", level="WARNING"
            ):
                await monitor.check_once()

            self.assertEqual(reader.calls, ["thsottiaux"])

    def test_format_reset_notification_truncates_long_text(self) -> None:
        long_text = "Global quota reset! " + ("x" * 600)
        message = format_reset_notification(_post("99", long_text))
        self.assertIn("…", message)
        self.assertIn("https://x.com/thsottiaux/status/99", message)

    def test_format_reset_notification_includes_quoted_post_and_author(self) -> None:
        quoted = XPost(
            id="2136234006907883978",
            handle="antigravity",
            text="A holiday surprise is waiting in the Antigravity app",
            url="https://x.com/antigravity/status/2136234006907883978",
            quoted_text="Santa is in town with gifts, resetting Gemini quota on Antigravity",
            quoted_handle="_mohansolo",
        )
        message = format_reset_notification(quoted)
        self.assertIn("X Reset Announcement (Antigravity / Gemini)", message)
        self.assertIn("@antigravity announced a reset:", message)
        self.assertIn("Quoted @_mohansolo:", message)
        self.assertIn("resetting Gemini quota on Antigravity", message)

    async def test_skips_duplicate_quote_notification_for_monitored_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            reader = FakeXReader(
                {
                    "_mohansolo": [
                        (_post("100", "Regular update", handle="_mohansolo"),),
                        (
                            _post("100", "Regular update", handle="_mohansolo"),
                            _post(
                                "101",
                                "Resetting Gemini quota for all Antigravity users!",
                                handle="_mohansolo",
                            ),
                        ),
                    ],
                    "antigravity": [
                        (_post("200", "Regular update", handle="antigravity"),),
                        (
                            _post("200", "Regular update", handle="antigravity"),
                            XPost(
                                id="201",
                                handle="antigravity",
                                text="Share what you are building below!",
                                url="https://x.com/antigravity/status/201",
                                quoted_text="Resetting Gemini quota for all Antigravity users!",
                                quoted_handle="_mohansolo",
                            ),
                        ),
                    ],
                }
            )
            sink = FakeSink()
            monitor = XAnnouncementAiResetMonitor(
                reader,
                sink,
                state_path=state_path,
                handles=("_mohansolo", "antigravity"),
                request_spacing_seconds=0.0,
            )

            self.assertFalse(await monitor.check_once())
            self.assertTrue(await monitor.check_once())
            self.assertEqual(len(sink.messages), 1)
            self.assertIn("@_mohansolo announced a reset:", sink.messages[0])


if __name__ == "__main__":
    unittest.main()

import logging
import tempfile
import unittest
from logging.handlers import RotatingFileHandler
from pathlib import Path

from unittest.mock import AsyncMock, patch

from tg_notification.cli import (
    _build_x_reader,
    _configure_logging,
    _run_x_announcement_ai_reset_once,
    _supervise_monitor,
)
from tg_notification.config import NotificationConfig
from tg_notification.x_posts import (
    RssXTimelineReader,
    SyndicationXTimelineReader,
    XApiV2TimelineReader,
)


class NotificationCliTests(unittest.TestCase):
    def test_configures_a_rotating_log_file(self) -> None:
        root_logger = logging.getLogger()
        previous_handlers = root_logger.handlers[:]
        with tempfile.TemporaryDirectory() as directory:
            try:
                root_logger.handlers.clear()
                log_path = Path(directory) / "logs" / "notifications.log"
                _configure_logging("INFO", log_path)
                self.assertTrue(
                    any(
                        isinstance(handler, RotatingFileHandler)
                        for handler in root_logger.handlers
                    )
                )
                logging.getLogger("tg_notification.test").info("test entry")

                self.assertIn("test entry", log_path.read_text(encoding="utf-8"))
            finally:
                for handler in root_logger.handlers:
                    handler.close()
                root_logger.handlers.clear()
                root_logger.handlers.extend(previous_handlers)


class NotificationSupervisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_supervise_monitor_restarts_after_unexpected_error(self) -> None:
        attempts = 0

        async def flaky_monitor() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("boom")

        with self.assertLogs("tg_notification.cli", level="ERROR") as logs:
            await _supervise_monitor(
                "Gemini", flaky_monitor, restart_delay_seconds=0.0
            )

        self.assertEqual(attempts, 2)
        self.assertTrue(any("Gemini monitor" in line for line in logs.output))

    async def test_run_x_announcement_ai_reset_once_executes_single_check(
        self,
    ) -> None:
        config = NotificationConfig(
            bot_token="token",
            target_chat=-100123,
            codex_app_server_command=("codex", "app-server"),
            codex_rate_limit_id="codex",
            codex_poll_seconds=900.0,
            state_path=Path("data/codex.json"),
            log_path=Path("data/logs/test.log"),
            log_level="INFO",
        )
        check_mock = AsyncMock(return_value=False)
        with patch("tg_notification.cli.XAnnouncementAiResetMonitor") as monitor_cls, patch(
            "tg_notification.cli.MultiAccountCodexRateLimitMonitor"
        ) as codex_cls, patch(
            "tg_notification.cli.MultiAccountGeminiRateLimitMonitor"
        ) as gemini_cls:
            monitor_cls.return_value.check_once = check_mock
            await _run_x_announcement_ai_reset_once(config)

        check_mock.assert_awaited_once()
        codex_cls.assert_not_called()
        gemini_cls.assert_not_called()

    async def test_build_x_reader_precedence(self) -> None:
        base = dict(
            bot_token="token",
            target_chat=-100123,
            codex_app_server_command=("codex", "app-server"),
            codex_rate_limit_id="codex",
            codex_poll_seconds=900.0,
            state_path=Path("data/codex.json"),
            log_path=Path("data/logs/test.log"),
            log_level="INFO",
        )
        self.assertIsInstance(
            _build_x_reader(NotificationConfig(**base)),
            SyndicationXTimelineReader,
        )
        self.assertIsInstance(
            _build_x_reader(
                NotificationConfig(
                    **base,
                    x_announcement_ai_reset_rss_url_template="https://rss.example.com/{handle}/rss",
                )
            ),
            RssXTimelineReader,
        )
        self.assertIsInstance(
            _build_x_reader(
                NotificationConfig(
                    **base,
                    x_api_bearer_token="secret",
                    x_announcement_ai_reset_rss_url_template="https://rss.example.com/{handle}/rss",
                )
            ),
            XApiV2TimelineReader,
        )


if __name__ == "__main__":
    unittest.main()

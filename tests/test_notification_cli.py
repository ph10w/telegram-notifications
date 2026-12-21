import logging
import tempfile
import unittest
from logging.handlers import RotatingFileHandler
from pathlib import Path

from tg_notification.cli import _configure_logging, _supervise_monitor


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
        self.assertTrue(any("Gemini-Monitor" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()

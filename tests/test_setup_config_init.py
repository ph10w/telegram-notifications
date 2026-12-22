import io
import os
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tg_forwarder.config import ForwarderConfig
from tg_notification.config import (
    NotificationConfig,
    X_ANNOUNCEMENT_AI_RESET_CONFIG_TOML,
)
from tg_setup.cli import main as setup_main
from tg_setup.config import AccountConfig
from tg_setup.config_init import DEFAULT_CONFIG_TEMPLATES, init_config_files


class SetupConfigInitTests(unittest.TestCase):
    def test_creates_valid_default_toml_files_matching_runtime_defaults(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            result = init_config_files(root)

            expected_paths = tuple(root / rel for rel, _ in DEFAULT_CONFIG_TEMPLATES)
            self.assertEqual(result.created, expected_paths)
            self.assertEqual(result.overwritten, ())
            self.assertEqual(result.skipped, ())

            for path in expected_paths:
                with path.open("rb") as handle:
                    parsed = tomllib.load(handle)
                self.assertIsInstance(parsed, dict)

            environment = {
                "TELEGRAM_API_ID": "123",
                "TELEGRAM_API_HASH": "secret",
                "TELEGRAM_SOURCE_CHATS": "-1001",
                "TELEGRAM_TARGET_CHAT": "-1002",
                "TELEGRAM_NOTIFICATION_BOT_TOKEN": "bot-secret",
                "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "-1003",
            }
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with (
                    patch.dict(os.environ, environment, clear=True),
                    patch("tg_forwarder.config.find_dotenv", return_value=str(root / ".env")),
                    patch("tg_forwarder.config.load_dotenv"),
                    patch("tg_setup.config.find_dotenv", return_value=str(root / ".env")),
                    patch("tg_setup.config.load_dotenv"),
                    patch("tg_notification.config.find_dotenv", return_value=str(root / ".env")),
                    patch("tg_notification.config.load_dotenv"),
                ):
                    forwarder = ForwarderConfig.from_env()
                    account = AccountConfig.from_env()
                    app_usage = NotificationConfig.from_env()
                    x_reset = NotificationConfig.from_env(
                        config_file=X_ANNOUNCEMENT_AI_RESET_CONFIG_TOML
                    )
            finally:
                os.chdir(old_cwd)

        self.assertEqual(forwarder.log_level, "INFO")
        self.assertEqual(forwarder.entity_cache_limit, 500)
        self.assertEqual(forwarder.initial_scan_limit, 100)
        self.assertEqual(forwarder.min_voice_duration_seconds, 0.0)
        self.assertFalse(forwarder.include_video_notes)
        self.assertEqual(forwarder.duration_exempt_authors, frozenset())

        self.assertEqual(account.entity_cache_limit, 500)

        self.assertEqual(app_usage.codex_poll_seconds, 900.0)
        self.assertEqual(app_usage.gemini_poll_seconds, 900.0)
        self.assertTrue(app_usage.gemini_enabled)

        self.assertEqual(x_reset.x_announcement_ai_reset_poll_minutes, 5)
        self.assertIsNone(x_reset.x_announcement_ai_reset_rss_url_template)

    def test_preserves_existing_files_unless_force_is_set(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config_dir = root / "config"
            config_dir.mkdir()
            existing = config_dir / "voice-forwarder.toml"
            existing.write_text('log_level = "DEBUG"\n', encoding="utf-8")

            first = init_config_files(root)
            self.assertEqual(
                first.created,
                (
                    root / "config/app-usage-reset.toml",
                    root / "config/x-announcement-ai-reset.toml",
                ),
            )
            self.assertEqual(first.skipped, (existing,))
            self.assertEqual(first.overwritten, ())
            self.assertEqual(existing.read_text(encoding="utf-8"), 'log_level = "DEBUG"\n')

            second = init_config_files(root, force=True)
            self.assertEqual(second.created, ())
            self.assertEqual(second.skipped, ())
            self.assertEqual(len(second.overwritten), 3)
            self.assertIn('log_level = "INFO"', existing.read_text(encoding="utf-8"))

    def test_cli_runs_init_config_and_rejects_force_for_other_commands(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            old_cwd = Path.cwd()
            stdout = io.StringIO()
            try:
                os.chdir(root)
                with (
                    patch("sys.argv", ["tg-setup", "init-config"]),
                    redirect_stdout(stdout),
                ):
                    setup_main()
            finally:
                os.chdir(old_cwd)

            self.assertTrue((root / "config" / "voice-forwarder.toml").is_file())
            self.assertIn("Created:", stdout.getvalue())

            stderr = io.StringIO()
            with (
                patch("sys.argv", ["tg-setup", "list-chats", "--force"]),
                redirect_stderr(stderr),
                self.assertRaises(SystemExit) as exited,
            ):
                setup_main()
            self.assertEqual(exited.exception.code, 2)
            self.assertIn("--force", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()

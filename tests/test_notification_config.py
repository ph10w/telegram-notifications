import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tg_notification.config import NotificationConfig
from tg_notification.errors import NotificationConfigError
from tg_notification.gemini_usage import DEFAULT_GEMINI_USAGE_ARGS, DEFAULT_GEMINI_USAGE_COMMAND
from tg_notification.x_posts import (
    DEFAULT_X_ANNOUNCEMENT_AI_RESET_ACCOUNTS,
    DEFAULT_X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES,
)


class NotificationConfigTests(unittest.TestCase):
    def test_explicit_app_server_executable_does_not_require_path(self) -> None:
        environment = {
            "TELEGRAM_NOTIFICATION_BOT_TOKEN": "token",
            "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "-100123",
            "CODEX_APP_SERVER_EXECUTABLE": r"D:\Tools\Codex\codex.exe",
            "CODEX_NOTIFICATION_STATE": r"D:\runtime\state.json",
            "TELEGRAM_NOTIFICATION_LOG": r"D:\runtime\notifications.log",
        }
        with patch.dict(os.environ, environment, clear=True):
            with patch(
                "tg_notification.config.find_dotenv", return_value=""
            ), patch("tg_notification.config.load_dotenv"), patch(
                "tg_notification.config._load_toml_config", return_value={}
            ):
                config = NotificationConfig.from_env()

        self.assertEqual(
            config.codex_app_server_command,
            (r"D:\Tools\Codex\codex.exe", "app-server"),
        )
        self.assertEqual(config.target_chat, -100123)
        self.assertEqual(config.codex_poll_seconds, 900.0)
        self.assertEqual(config.state_path, Path(r"D:\runtime\state.json"))
        self.assertEqual(config.log_path, Path(r"D:\runtime\notifications.log"))

    def test_command_setting_is_used_when_no_executable_is_configured(self) -> None:
        environment = {
            "TELEGRAM_NOTIFICATION_BOT_TOKEN": "token",
            "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "general-alerts",
            "CODEX_APP_SERVER_COMMAND": "codex app-server",
            "CODEX_NOTIFICATION_STATE": r"D:\runtime\state.json",
            "TELEGRAM_NOTIFICATION_LOG": r"D:\runtime\notifications.log",
        }
        with patch.dict(os.environ, environment, clear=True):
            with patch(
                "tg_notification.config.find_dotenv", return_value=""
            ), patch("tg_notification.config.load_dotenv"), patch(
                "tg_notification.config._load_toml_config", return_value={}
            ):
                config = NotificationConfig.from_env()

        self.assertEqual(config.codex_app_server_command, ("codex", "app-server"))
        self.assertTrue(config.gemini_enabled)
        self.assertEqual(config.gemini_usage_command, DEFAULT_GEMINI_USAGE_COMMAND)
        self.assertEqual(config.gemini_usage_group, "Gemini Models")
        self.assertEqual(config.gemini_poll_seconds, 900.0)
        self.assertEqual(config.gemini_state_path, Path(r"D:\runtime\gemini-rate-limit.json"))
        self.assertEqual(
            config.x_announcement_ai_reset_accounts,
            DEFAULT_X_ANNOUNCEMENT_AI_RESET_ACCOUNTS,
        )
        self.assertEqual(
            config.x_announcement_ai_reset_poll_minutes,
            DEFAULT_X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES,
        )
        self.assertEqual(
            config.x_announcement_ai_reset_state_path,
            Path(r"D:\runtime\x-announcement-ai-reset.json"),
        )
        self.assertIsNone(config.x_api_bearer_token)
        self.assertIsNone(config.x_announcement_ai_reset_rss_url_template)

    def test_x_announcement_ai_reset_settings_can_be_configured(self) -> None:
        environment = {
            "TELEGRAM_NOTIFICATION_BOT_TOKEN": "token",
            "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "-100123",
            "CODEX_NOTIFICATION_STATE": r"D:\runtime\state.json",
            "TELEGRAM_NOTIFICATION_LOG": r"D:\runtime\notifications.log",
            "X_ANNOUNCEMENT_AI_RESET_ACCOUNTS": "@thsottiaux, _mohansolo, THSOTTIAUX",
            "X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES": "2",
            "X_ANNOUNCEMENT_AI_RESET_STATE": r"D:\runtime\custom-x.json",
            "X_API_BEARER_TOKEN": "secret-token",
            "X_ANNOUNCEMENT_AI_RESET_RSS_URL_TEMPLATE": "https://rss.example.com/{handle}/rss",
        }
        with patch.dict(os.environ, environment, clear=True):
            with patch(
                "tg_notification.config.find_dotenv", return_value=""
            ), patch("tg_notification.config.load_dotenv"), patch(
                "tg_notification.config._load_toml_config", return_value={}
            ):
                config = NotificationConfig.from_env()

        self.assertEqual(
            config.x_announcement_ai_reset_accounts, ("thsottiaux", "_mohansolo")
        )
        self.assertEqual(config.x_announcement_ai_reset_poll_minutes, 2)
        self.assertEqual(
            config.x_announcement_ai_reset_state_path,
            Path(r"D:\runtime\custom-x.json"),
        )
        self.assertEqual(config.x_api_bearer_token, "secret-token")
        self.assertEqual(
            config.x_announcement_ai_reset_rss_url_template,
            "https://rss.example.com/{handle}/rss",
        )

    def test_invalid_x_announcement_ai_reset_settings_raise_config_error(self) -> None:
        base_env = {
            "TELEGRAM_NOTIFICATION_BOT_TOKEN": "token",
            "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "-100123",
            "CODEX_NOTIFICATION_STATE": r"D:\runtime\state.json",
            "TELEGRAM_NOTIFICATION_LOG": r"D:\runtime\notifications.log",
        }
        invalid_cases = [
            {"X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES": "0"},
            {"X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES": "1.5"},
            {"X_ANNOUNCEMENT_AI_RESET_ACCOUNTS": "invalid-handle!"},
            {"X_ANNOUNCEMENT_AI_RESET_ACCOUNTS": " , "},
            {
                "X_ANNOUNCEMENT_AI_RESET_RSS_URL_TEMPLATE": "https://rss.example.com/no-placeholder"
            },
            {
                "X_ANNOUNCEMENT_AI_RESET_RSS_URL_TEMPLATE": "ftp://rss.example.com/{handle}/rss"
            },
        ]
        for extra in invalid_cases:
            with self.subTest(extra=extra):
                with patch.dict(os.environ, {**base_env, **extra}, clear=True):
                    with patch(
                        "tg_notification.config.find_dotenv", return_value=""
                    ), patch("tg_notification.config.load_dotenv"), patch(
                "tg_notification.config._load_toml_config", return_value={}
            ):
                        with self.assertRaises(NotificationConfigError):
                            NotificationConfig.from_env()

    def test_gemini_settings_can_be_configured_and_disabled(self) -> None:
        environment = {
            "TELEGRAM_NOTIFICATION_BOT_TOKEN": "token",
            "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "-100123",
            "CODEX_NOTIFICATION_STATE": r"D:\runtime\state.json",
            "TELEGRAM_NOTIFICATION_LOG": r"D:\runtime\notifications.log",
            "GEMINI_MONITOR_ENABLED": "false",
            "GEMINI_USAGE_EXECUTABLE": r"C:\Tools\agy.exe",
            "GEMINI_USAGE_GROUP": "Gemini Models",
            "GEMINI_RATE_LIMIT_POLL_SECONDS": "300",
            "GEMINI_NOTIFICATION_STATE": r"D:\runtime\custom-gemini.json",
        }
        with patch.dict(os.environ, environment, clear=True):
            with patch(
                "tg_notification.config.find_dotenv", return_value=""
            ), patch("tg_notification.config.load_dotenv"), patch(
                "tg_notification.config._load_toml_config", return_value={}
            ):
                config = NotificationConfig.from_env()

        self.assertFalse(config.gemini_enabled)
        self.assertEqual(
            config.gemini_usage_command,
            (r"C:\Tools\agy.exe", *DEFAULT_GEMINI_USAGE_ARGS),
        )
        self.assertEqual(config.gemini_poll_seconds, 300.0)
        self.assertEqual(config.gemini_state_path, Path(r"D:\runtime\custom-gemini.json"))

    def test_invalid_gemini_enabled_flag_raises_config_error(self) -> None:
        environment = {
            "TELEGRAM_NOTIFICATION_BOT_TOKEN": "token",
            "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "-100123",
            "CODEX_NOTIFICATION_STATE": r"D:\runtime\state.json",
            "TELEGRAM_NOTIFICATION_LOG": r"D:\runtime\notifications.log",
            "GEMINI_MONITOR_ENABLED": "maybe",
        }
        with patch.dict(os.environ, environment, clear=True):
            with patch(
                "tg_notification.config.find_dotenv", return_value=""
            ), patch("tg_notification.config.load_dotenv"), patch(
                "tg_notification.config._load_toml_config", return_value={}
            ):
                with self.assertRaises(NotificationConfigError):
                    NotificationConfig.from_env()

    def test_loads_public_settings_from_split_config_toml_and_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            (root / "config" / "app-usage-reset.toml").write_text(
                r"""
log_level = "debug"

[codex]
app_server_executable = 'D:\Tools\codex.exe'
poll_seconds = 300
rate_limit_id = "codex-custom"

[gemini]
enabled = false
usage_executable = 'D:\Tools\agy.exe'
usage_group = "Custom Group"
""",
                encoding="utf-8",
            )
            (root / "config" / "x-announcement-ai-reset.toml").write_text(
                r"""
log_level = "warning"
log_path = "data/logs/x.log"

[x_announcement_ai_reset]
accounts = ["@thsottiaux", "GeminiApp"]
poll_minutes = 15
rss_url_template = "https://rss.example.com/{handle}/rss"
""",
                encoding="utf-8",
            )
            environment = {
                "TELEGRAM_NOTIFICATION_BOT_TOKEN": "token",
                "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "-100123",
                "CODEX_NOTIFICATION_STATE": str(root / "codex.json"),
                "TELEGRAM_NOTIFICATION_LOG": str(root / "notifications.log"),
                "X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES": "7",
            }
            with patch.dict(os.environ, environment, clear=True), patch(
                "tg_notification.config.find_dotenv", return_value=str(root / ".env")
            ), patch("tg_notification.config.load_dotenv"):
                notif_config = NotificationConfig.from_env()
                with patch(
                    "tg_notification.config.Path.cwd", return_value=root
                ):
                    x_config = NotificationConfig.from_env(
                        config_file="config/x-announcement-ai-reset.toml"
                    )

        self.assertEqual(notif_config.log_level, "DEBUG")
        self.assertEqual(
            notif_config.codex_app_server_command, ("D:\\Tools\\codex.exe", "app-server")
        )
        self.assertEqual(notif_config.codex_poll_seconds, 300.0)
        self.assertEqual(notif_config.codex_rate_limit_id, "codex-custom")
        self.assertFalse(notif_config.gemini_enabled)
        self.assertEqual(
            notif_config.gemini_usage_command,
            ("D:\\Tools\\agy.exe", *DEFAULT_GEMINI_USAGE_ARGS),
        )
        self.assertEqual(notif_config.gemini_usage_group, "Custom Group")
        self.assertEqual(x_config.log_level, "WARNING")
        self.assertEqual(x_config.x_announcement_ai_reset_accounts, ("thsottiaux", "GeminiApp"))
        self.assertEqual(x_config.x_announcement_ai_reset_poll_minutes, 7)
        self.assertEqual(
            x_config.x_announcement_ai_reset_rss_url_template,
            "https://rss.example.com/{handle}/rss",
        )

    def test_invalid_toml_accounts_type_raises_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            (root / "config" / "x-announcement-ai-reset.toml").write_text(
                '[x_announcement_ai_reset]\naccounts = "thsottiaux"\n',
                encoding="utf-8",
            )
            environment = {
                "TELEGRAM_NOTIFICATION_BOT_TOKEN": "token",
                "TELEGRAM_GENERAL_NOTIFICATION_CHAT": "-100123",
                "CODEX_NOTIFICATION_STATE": str(root / "codex.json"),
                "TELEGRAM_NOTIFICATION_LOG": str(root / "notifications.log"),
            }
            with patch.dict(os.environ, environment, clear=True), patch(
                "tg_notification.config.find_dotenv", return_value=str(root / ".env")
            ), patch("tg_notification.config.load_dotenv"):
                with self.assertRaisesRegex(
                    NotificationConfigError, "x-announcement-ai-reset\\.toml"
                ):
                    NotificationConfig.from_env(
                        config_file="config/x-announcement-ai-reset.toml"
                    )


if __name__ == "__main__":
    unittest.main()

import argparse
import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path

from tg_api.bot_gateway import TelegramBotGateway
from tg_api.errors import TelegramApiError

from .codex_accounts import CodexAccountProfileStore
from .codex_app_server import CodexAccountRateLimitReader
from .codex_monitor import MultiAccountCodexRateLimitMonitor
from .config import (
    NotificationConfig,
    NotificationConfigError,
    X_ANNOUNCEMENT_AI_RESET_CONFIG_TOML,
)
from .errors import CodexAppServerError, GeminiUsageError, XFeedError
from .gemini_monitor import MultiAccountGeminiRateLimitMonitor
from .gemini_usage import GeminiUsageRateLimitReader
from .sinks import TelegramNotificationSink
from .x_posts import (
    RssXTimelineReader,
    SyndicationXTimelineReader,
    XApiV2TimelineReader,
    XTimelineReader,
)
from .x_announcement_ai_reset import XAnnouncementAiResetMonitor

LOGGER = logging.getLogger(__name__)
LOG_MAX_BYTES = 2_000_000
LOG_BACKUP_COUNT = 3
MONITOR_RESTART_DELAY_SECONDS = 60.0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-notification",
        description="Run general Telegram notifications and monitors.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        help=(
            "Start local Codex and Gemini usage monitors (default), "
            "run a single X reset check with x-announcement-ai-reset, "
            "send a test notification with send-test, or send a custom text message with send."
        ),
    )
    parser.add_argument("message", nargs="*", help="Message text for the send command.")
    return parser


def _configure_logging(level: str, log_path: Path) -> None:
    numeric_level = getattr(logging, level, None)
    if not isinstance(numeric_level, int):
        raise NotificationConfigError(f"Unknown LOG_LEVEL: {level}")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError as exc:
        raise NotificationConfigError(
            f"Could not open notification log: {log_path}"
        ) from exc
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[handler],
    )


def _build_sink(config: NotificationConfig) -> TelegramNotificationSink:
    return TelegramNotificationSink(
        TelegramBotGateway(config.bot_token, config.target_chat)
    )


async def _send_text(config: NotificationConfig, text: str) -> None:
    await _build_sink(config).send_text(text)


async def _supervise_monitor(
    name: str,
    run_once: Callable[[], Awaitable[None]],
    *,
    restart_delay_seconds: float = MONITOR_RESTART_DELAY_SECONDS,
) -> None:
    while True:
        try:
            await run_once()
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception(
                "Unexpected error in %s monitor; restarting in %g seconds.",
                name,
                restart_delay_seconds,
            )
            await asyncio.sleep(restart_delay_seconds)


def _build_x_reader(config: NotificationConfig) -> XTimelineReader:
    if config.x_api_bearer_token:
        return XApiV2TimelineReader(config.x_api_bearer_token)
    if config.x_announcement_ai_reset_rss_url_template:
        return RssXTimelineReader(config.x_announcement_ai_reset_rss_url_template)
    return SyndicationXTimelineReader()


def _build_x_announcement_ai_reset_monitor(
    config: NotificationConfig,
    sink: TelegramNotificationSink | None = None,
) -> XAnnouncementAiResetMonitor:
    notification_sink = sink or _build_sink(config)
    return XAnnouncementAiResetMonitor(
        _build_x_reader(config),
        notification_sink,
        state_path=config.x_announcement_ai_reset_state_path,
        handles=config.x_announcement_ai_reset_accounts,
    )


async def _run_x_announcement_ai_reset_once(config: NotificationConfig) -> None:
    monitor = _build_x_announcement_ai_reset_monitor(config)
    await monitor.check_once()


async def _run_monitors(config: NotificationConfig) -> None:
    sink = _build_sink(config)
    profile_store = CodexAccountProfileStore(
        CodexAccountProfileStore.source_home_from_environment(),
        config.state_path.parent / "codex-accounts",
    )
    codex_monitor = MultiAccountCodexRateLimitMonitor(
        CodexAccountRateLimitReader(config.codex_app_server_command, profile_store),
        sink,
        state_path=config.state_path,
        rate_limit_id=config.codex_rate_limit_id,
        poll_seconds=config.codex_poll_seconds,
        profile_store=profile_store,
    )
    tasks = [_supervise_monitor("Codex", codex_monitor.run)]
    if config.gemini_enabled:
        gemini_monitor = MultiAccountGeminiRateLimitMonitor(
            GeminiUsageRateLimitReader(
                config.gemini_usage_command,
                group_name=config.gemini_usage_group,
            ),
            sink,
            state_path=config.gemini_state_path,
            group_name=config.gemini_usage_group,
            poll_seconds=config.gemini_poll_seconds,
        )
        tasks.append(_supervise_monitor("Gemini", gemini_monitor.run))
    await asyncio.gather(*tasks)


def main() -> None:
    args = _parser().parse_args()
    try:
        config = (
            NotificationConfig.from_env(
                config_file=X_ANNOUNCEMENT_AI_RESET_CONFIG_TOML
            )
            if args.command == "x-announcement-ai-reset"
            else NotificationConfig.from_env()
        )
        _configure_logging(config.log_level, config.log_path)
        if args.command == "send-test":
            asyncio.run(
                _send_text(
                    config,
                    "Telegram notifications are configured correctly.",
                )
            )
        elif args.command == "send":
            if not args.message:
                raise NotificationConfigError(
                    "The send command requires at least one text argument."
                )
            asyncio.run(_send_text(config, " ".join(args.message)))
        elif args.command == "run":
            asyncio.run(_run_monitors(config))
        elif args.command == "x-announcement-ai-reset":
            asyncio.run(_run_x_announcement_ai_reset_once(config))
        else:
            raise NotificationConfigError(f"Unknown command: {args.command}")
    except (NotificationConfigError, ValueError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except (CodexAppServerError, GeminiUsageError, XFeedError, TelegramApiError) as exc:
        print(f"Notification error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        print("Notification monitor stopped.")


if __name__ == "__main__":
    main()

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
from .config import NotificationConfig, NotificationConfigError
from .errors import CodexAppServerError, GeminiUsageError
from .gemini_monitor import MultiAccountGeminiRateLimitMonitor
from .gemini_usage import GeminiUsageRateLimitReader
from .sinks import TelegramNotificationSink

LOGGER = logging.getLogger(__name__)
LOG_MAX_BYTES = 2_000_000
LOG_BACKUP_COUNT = 3
MONITOR_RESTART_DELAY_SECONDS = 60.0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-notification",
        description="Allgemeine Telegram-Benachrichtigungen ausführen.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        help=(
            "Codex- und Gemini-Nutzungsmonitor starten (Standard), eine "
            "Testmeldung senden oder mit send eine eigene Textmeldung senden."
        ),
    )
    parser.add_argument("message", nargs="*", help="Text für den send-Befehl.")
    return parser


def _configure_logging(level: str, log_path: Path) -> None:
    numeric_level = getattr(logging, level, None)
    if not isinstance(numeric_level, int):
        raise NotificationConfigError(f"Unbekanntes LOG_LEVEL: {level}")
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
            f"Benachrichtigungslog kann nicht geöffnet werden: {log_path}"
        ) from exc
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[handler],
    )


async def _send_text(config: NotificationConfig, text: str) -> None:
    sink = TelegramNotificationSink(
        TelegramBotGateway(config.bot_token, config.target_chat)
    )
    await sink.send_text(text)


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
                "Unerwarteter Fehler im %s-Monitor; Neustart in %g Sekunden.",
                name,
                restart_delay_seconds,
            )
            await asyncio.sleep(restart_delay_seconds)


async def _run_monitors(config: NotificationConfig) -> None:
    sink = TelegramNotificationSink(
        TelegramBotGateway(config.bot_token, config.target_chat)
    )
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
        config = NotificationConfig.from_env()
        _configure_logging(config.log_level, config.log_path)
        if args.command == "send-test":
            asyncio.run(
                _send_text(
                    config,
                    "Telegram-Benachrichtigungen sind korrekt konfiguriert.",
                )
            )
        elif args.command == "send":
            if not args.message:
                raise NotificationConfigError(
                    "Der Befehl send benötigt mindestens ein Textargument."
                )
            asyncio.run(_send_text(config, " ".join(args.message)))
        elif args.command == "run":
            asyncio.run(_run_monitors(config))
        else:
            raise NotificationConfigError(f"Unbekannter Befehl: {args.command}")
    except (NotificationConfigError, ValueError) as exc:
        print(f"Konfigurationsfehler: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except (CodexAppServerError, GeminiUsageError, TelegramApiError) as exc:
        print(f"Benachrichtigungsfehler: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        print("Benachrichtigungsmonitor beendet.")


if __name__ == "__main__":
    main()

import argparse
import asyncio
import logging
import re
import sys
from datetime import timedelta

from .bootstrap import reset_forwarder, run_monitoring
from .config import ChatRef, ConfigError, ForwarderConfig, parse_chat_ref
from .errors import TelegramServiceError

RESET_PERIOD_PATTERN = re.compile(r"^(?P<amount>[1-9]\d*)(?P<unit>[HDW])$", re.IGNORECASE)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-forwarder",
        description="Monitor Telegram groups and forward voice messages.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        help=(
            "Start monitoring or reset scan state completely or for a time period, "
            "e.g. reset=1W (default: run)."
        ),
    )
    parser.add_argument(
        "--source",
        type=parse_chat_ref,
        metavar="CHAT",
        help=(
            "Limit reset to one source chat, e.g. "
            "--source=-1001234567890 or --source=@group."
        ),
    )
    return parser


def parse_command(value: str) -> tuple[str, timedelta | None]:
    if value == "run":
        return value, None
    if value == "reset":
        return value, None
    if value.lower().startswith("reset="):
        raw_period = value.partition("=")[2]
        match = RESET_PERIOD_PATTERN.fullmatch(raw_period)
        if not match:
            raise ConfigError(
                "Reset period must be a positive integer followed by H, D, or W, "
                "e.g. reset=24H, reset=7D, or reset=1W."
            )
        amount = int(match.group("amount"))
        unit = match.group("unit").upper()
        try:
            if unit == "H":
                return "reset", timedelta(hours=amount)
            if unit == "D":
                return "reset", timedelta(days=amount)
            return "reset", timedelta(weeks=amount)
        except OverflowError as exc:
            raise ConfigError("Reset period is too large.") from exc
    raise ConfigError(f"Unknown command: {value}")


def _configure_logging(level: str) -> None:
    numeric_level = getattr(logging, level, None)
    if not isinstance(numeric_level, int):
        raise ConfigError(f"Unknown LOG_LEVEL: {level}")
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> None:
    args = _parser().parse_args()
    try:
        command, reset_period = parse_command(args.command)
        source_chat: ChatRef | None = args.source
        if source_chat is not None and command != "reset":
            raise ConfigError("--source can only be used with reset.")
        if command == "reset":
            config = ForwarderConfig.from_env()
            _configure_logging(config.log_level)
            result = asyncio.run(
                reset_forwarder(config, reset_period, source_chat)
            )
            scope = f" for source {source_chat}" if source_chat is not None else ""
            if result.cutoff is None:
                print(
                    f"Reset scan state{scope} ({result.state_db}): "
                    f"removed {result.cursor_count} cursor(s) and "
                    f"{result.history_count} known message(s)."
                )
            else:
                print(
                    f"Reset scan state{scope} since "
                    f"{result.cutoff.astimezone():%Y-%m-%d %H:%M:%S %Z} "
                    f"({result.state_db}): reset {result.cursor_count} cursor(s) "
                    f"and removed {result.history_count} known message(s)."
                )
            print(
                f"Deleted {result.deleted_target_count} matching message(s) "
                "in the target chat."
            )
            if result.unavailable_target_count:
                print(
                    f"WARNING: {result.unavailable_target_count} older message(s) "
                    "or message(s) belonging to another target chat could not be "
                    "deleted automatically.",
                    file=sys.stderr,
                )
        else:
            config = ForwarderConfig.from_env()
            _configure_logging(config.log_level)
            asyncio.run(run_monitoring(config))
    except (ConfigError, ValueError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except TelegramServiceError as exc:
        print(f"Telegram error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        print("Monitoring stopped.")


if __name__ == "__main__":
    main()

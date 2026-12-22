import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .bot_setup import configure_bot
from .config import AccountConfig, ConfigError
from .config_init import init_config_files
from .errors import SetupError
from .service import list_available_chats


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-setup",
        description="Set up Telegram for the forwarder and notifications.",
    )
    parser.add_argument(
        "command",
        choices=("list-chats", "configure-bot", "init-config"),
        help="List chat IDs, configure the shared bot, or create default config/*.toml files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing config/*.toml files with defaults (only valid with init-config).",
    )
    return parser


def _configure_logging(level: str) -> None:
    numeric_level = getattr(logging, level, None)
    if not isinstance(numeric_level, int):
        raise ConfigError(f"Unknown LOG_LEVEL: {level}")
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _print_init_config_result(base_dir: Path, force: bool) -> None:
    result = init_config_files(base_dir, force=force)
    for path in result.created:
        print(f"Created:     {path.relative_to(base_dir).as_posix()}")
    for path in result.overwritten:
        print(f"Overwritten: {path.relative_to(base_dir).as_posix()}")
    for path in result.skipped:
        print(f"Existing:    {path.relative_to(base_dir).as_posix()} (skipped; pass --force to reset)")


def main() -> None:
    args = _parser().parse_args()
    command = args.command
    try:
        if args.force and command != "init-config":
            raise ConfigError("--force can only be used with init-config.")
        if command == "init-config":
            _print_init_config_result(Path.cwd(), force=args.force)
            return
        if command == "configure-bot":
            configure_bot(Path.cwd() / ".env")
            return

        config = AccountConfig.from_env()
        _configure_logging(config.log_level)
        dialogs = asyncio.run(list_available_chats(config))
        print(f"{'ID':>16}  {'Type':<10}  Name")
        print(f"{'-' * 16}  {'-' * 10}  {'-' * 40}")
        for dialog in dialogs:
            print(f"{dialog.id:>16}  {dialog.kind:<10}  {dialog.name}")
    except (ConfigError, ValueError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except SetupError as exc:
        print(f"Setup error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import find_dotenv, load_dotenv

CONFIG_TOML_NAME = "config/voice-forwarder.toml"


class ConfigError(ValueError):
    """Raised when setup configuration is missing or invalid."""


def _load_toml_config(dotenv_directory: Path | None) -> dict[str, Any]:
    config_path = (dotenv_directory or Path.cwd().resolve()) / CONFIG_TOML_NAME
    if not config_path.is_file():
        return {}
    try:
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Could not read {CONFIG_TOML_NAME}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _toml_value(data: dict[str, Any], section: str | None, key: str) -> Any:
    if section is None:
        return data.get(key)
    table = data.get(section)
    if table is None:
        return None
    if not isinstance(table, dict):
        raise ConfigError(f"[{section}] in {CONFIG_TOML_NAME} must be a table.")
    return table.get(key)


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"Environment variable {name} is missing.")
    return value


def _integer(
    name: str,
    default: int | None = None,
    *,
    minimum: int,
    toml_value: Any = None,
) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        if toml_value is not None:
            if isinstance(toml_value, bool) or not isinstance(toml_value, int):
                raise ConfigError(f"{name} in {CONFIG_TOML_NAME} must be an integer.")
            if toml_value < minimum:
                raise ConfigError(f"{name} must be at least {minimum}.")
            return toml_value
        if default is None:
            raise ConfigError(f"Environment variable {name} is missing.")
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer.") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}.")
    return value


def _string(name: str, default: str, *, toml_value: Any = None) -> str:
    raw = os.getenv(name)
    if raw is not None and raw.strip():
        return raw.strip()
    if toml_value is not None:
        if not isinstance(toml_value, str):
            raise ConfigError(f"{name} in {CONFIG_TOML_NAME} must be a string.")
        if toml_value.strip():
            return toml_value.strip()
    return default


def _load_environment() -> Path | None:
    dotenv_file = find_dotenv()
    if not dotenv_file:
        load_dotenv()
        return None

    dotenv_path = Path(dotenv_file).resolve()
    load_dotenv(dotenv_path)
    return dotenv_path.parent


def _session_path(dotenv_directory: Path | None, *, toml_value: Any = None) -> Path:
    path = Path(_string("TELEGRAM_SESSION", "data/telegram-monitor", toml_value=toml_value))
    if path.is_absolute():
        return path

    current_directory = Path.cwd().resolve()
    if dotenv_directory is None:
        raise ConfigError(
            f"TELEGRAM_SESSION is relative ({path}), but no .env was found in "
            f"{current_directory}. Run the command from the directory containing "
            ".env or use an absolute path."
        )
    if current_directory != dotenv_directory:
        raise ConfigError(
            f"TELEGRAM_SESSION is relative ({path}), but the loaded .env is in "
            f"{dotenv_directory}. Run the command from that directory or use an "
            "absolute path."
        )
    return path


@dataclass(frozen=True, slots=True)
class AccountConfig:
    api_id: int
    api_hash: str
    phone: str | None
    session_path: Path
    log_level: str
    entity_cache_limit: int

    @classmethod
    def from_env(cls) -> "AccountConfig":
        dotenv_directory = _load_environment()
        toml_data = _load_toml_config(dotenv_directory)
        log_level = _string(
            "LOG_LEVEL",
            "INFO",
            toml_value=_toml_value(toml_data, None, "log_level"),
        ).upper()
        return cls(
            api_id=_integer("TELEGRAM_API_ID", minimum=1),
            api_hash=_required("TELEGRAM_API_HASH"),
            phone=os.getenv("TELEGRAM_PHONE", "").strip() or None,
            session_path=_session_path(
                dotenv_directory,
                toml_value=_toml_value(toml_data, "forwarder", "session_path"),
            ),
            log_level=log_level or "INFO",
            entity_cache_limit=_integer(
                "TELETHON_ENTITY_CACHE_LIMIT",
                default=500,
                minimum=100,
                toml_value=_toml_value(toml_data, "forwarder", "entity_cache_limit"),
            ),
        )

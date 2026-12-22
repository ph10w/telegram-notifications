import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import find_dotenv, load_dotenv

type ChatRef = int | str

_AUTHOR_ID_PATTERN = re.compile(r"[+-]?\d+")
_AUTHOR_USERNAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{3,31}")
CONFIG_TOML_NAME = "config/voice-forwarder.toml"


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


def parse_chat_ref(value: str) -> ChatRef:
    value = value.strip()
    if not value:
        raise ConfigError("Empty Telegram chat references are not allowed.")
    try:
        return int(value)
    except ValueError:
        return value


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
    minimum: int = 0,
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


def _number(
    name: str,
    default: float = 0.0,
    *,
    minimum: float = 0.0,
    toml_value: Any = None,
) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        if toml_value is not None:
            if isinstance(toml_value, bool) or not isinstance(toml_value, (int, float)):
                raise ConfigError(f"{name} in {CONFIG_TOML_NAME} must be a number.")
            value = float(toml_value)
            if not math.isfinite(value) or value < minimum:
                raise ConfigError(f"{name} must be at least {minimum:g}.")
            return value
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number.") from exc
    if not math.isfinite(value) or value < minimum:
        raise ConfigError(f"{name} must be at least {minimum:g}.")
    return value


def _boolean(name: str, default: bool = False, *, toml_value: Any = None) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        if toml_value is not None:
            if not isinstance(toml_value, bool):
                raise ConfigError(f"{name} in {CONFIG_TOML_NAME} must be true or false.")
            return toml_value
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false.")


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


def _runtime_path(
    name: str,
    default: str,
    dotenv_directory: Path | None,
    *,
    toml_value: Any = None,
) -> Path:
    path = Path(_string(name, default, toml_value=toml_value))
    if path.is_absolute():
        return path

    current_directory = Path.cwd().resolve()
    if dotenv_directory is None:
        raise ConfigError(
            f"{name} is relative ({path}), but no .env was found in "
            f"{current_directory}. Run the command from the directory containing "
            ".env or use an absolute path."
        )
    if current_directory != dotenv_directory:
        raise ConfigError(
            f"{name} is relative ({path}), but the loaded .env is in "
            f"{dotenv_directory}. Run the command from that directory or use an "
            "absolute path."
        )
    return path


def _notification_bot_token() -> str:
    return _required("TELEGRAM_NOTIFICATION_BOT_TOKEN")


def _duration_exempt_authors(toml_value: Any = None) -> frozenset[str]:
    raw_env = os.getenv("MIN_VOICE_DURATION_EXEMPT_AUTHORS")
    if raw_env is not None and raw_env.strip():
        items = [part.strip() for part in raw_env.split(",")]
    elif toml_value is not None:
        if not isinstance(toml_value, list) or not all(
            isinstance(entry, (str, int)) and not isinstance(entry, bool)
            for entry in toml_value
        ):
            raise ConfigError(
                f"duration_exempt_authors in [forwarder] ({CONFIG_TOML_NAME}) "
                "must be a list of Telegram user IDs or @usernames."
            )
        items = [str(entry).strip() for entry in toml_value]
    else:
        return frozenset()

    authors: set[str] = set()
    for item in items:
        if not item:
            continue
        if _AUTHOR_ID_PATTERN.fullmatch(item):
            authors.add(f"sender:{int(item)}")
            continue
        username = item.removeprefix("@").casefold()
        if not _AUTHOR_USERNAME_PATTERN.fullmatch(username):
            raise ConfigError(
                "MIN_VOICE_DURATION_EXEMPT_AUTHORS must contain comma-separated "
                "Telegram user IDs or @usernames."
            )
        authors.add(f"username:{username}")
    return frozenset(authors)


@dataclass(frozen=True, slots=True)
class BaseConfig:
    api_id: int
    api_hash: str
    phone: str | None
    session_path: Path
    state_db: Path
    log_level: str
    entity_cache_limit: int

    @classmethod
    def _from_loaded(
        cls,
        dotenv_directory: Path | None,
        toml_data: dict[str, Any],
    ) -> "BaseConfig":
        session_path = _runtime_path(
            "TELEGRAM_SESSION",
            "data/telegram-monitor",
            dotenv_directory,
            toml_value=_toml_value(toml_data, "forwarder", "session_path"),
        )
        state_db = _runtime_path(
            "STATE_DB",
            "data/forwarder.sqlite3",
            dotenv_directory,
            toml_value=_toml_value(toml_data, "forwarder", "state_db"),
        )
        phone = os.getenv("TELEGRAM_PHONE", "").strip() or None
        log_level = _string(
            "LOG_LEVEL",
            "INFO",
            toml_value=_toml_value(toml_data, None, "log_level"),
        ).upper()
        return cls(
            api_id=_integer("TELEGRAM_API_ID", minimum=1),
            api_hash=_required("TELEGRAM_API_HASH"),
            phone=phone,
            session_path=session_path,
            state_db=state_db,
            log_level=log_level or "INFO",
            entity_cache_limit=_integer(
                "TELETHON_ENTITY_CACHE_LIMIT",
                500,
                minimum=100,
                toml_value=_toml_value(toml_data, "forwarder", "entity_cache_limit"),
            ),
        )

    @classmethod
    def from_env(cls) -> "BaseConfig":
        dotenv_directory = _load_environment()
        toml_data = _load_toml_config(dotenv_directory)
        return cls._from_loaded(dotenv_directory, toml_data)


@dataclass(frozen=True, slots=True)
class ForwarderConfig(BaseConfig):
    source_chats: tuple[ChatRef, ...]
    target_chat: ChatRef
    initial_scan_limit: int
    min_voice_duration_seconds: float
    include_video_notes: bool
    notification_bot_token: str = field(default="", repr=False)
    duration_exempt_authors: frozenset[str] = frozenset()

    def is_duration_exempt_author(
        self, author_identifiers: frozenset[str] | None
    ) -> bool:
        return bool(author_identifiers) and not author_identifiers.isdisjoint(
            self.duration_exempt_authors
        )

    @classmethod
    def from_env(cls) -> "ForwarderConfig":
        dotenv_directory = _load_environment()
        toml_data = _load_toml_config(dotenv_directory)
        base = BaseConfig._from_loaded(dotenv_directory, toml_data)
        notification_bot_token = _notification_bot_token()
        raw_sources = _required("TELEGRAM_SOURCE_CHATS")
        sources = tuple(parse_chat_ref(item) for item in raw_sources.split(",") if item.strip())
        if not sources:
            raise ConfigError("TELEGRAM_SOURCE_CHATS does not contain any source.")
        return cls(
            api_id=base.api_id,
            api_hash=base.api_hash,
            phone=base.phone,
            session_path=base.session_path,
            state_db=base.state_db,
            log_level=base.log_level,
            entity_cache_limit=base.entity_cache_limit,
            source_chats=sources,
            target_chat=parse_chat_ref(_required("TELEGRAM_TARGET_CHAT")),
            initial_scan_limit=_integer(
                "INITIAL_SCAN_LIMIT",
                100,
                toml_value=_toml_value(toml_data, "forwarder", "initial_scan_limit"),
            ),
            min_voice_duration_seconds=_number(
                "MIN_VOICE_DURATION_SECONDS",
                toml_value=_toml_value(
                    toml_data, "forwarder", "min_voice_duration_seconds"
                ),
            ),
            include_video_notes=_boolean(
                "INCLUDE_VIDEO_NOTES",
                False,
                toml_value=_toml_value(toml_data, "forwarder", "include_video_notes"),
            ),
            notification_bot_token=notification_bot_token,
            duration_exempt_authors=_duration_exempt_authors(
                _toml_value(toml_data, "forwarder", "duration_exempt_authors")
            ),
        )

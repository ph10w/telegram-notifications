import math
import os
import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import find_dotenv, load_dotenv

from .errors import NotificationConfigError
from .gemini_usage import (
    DEFAULT_GEMINI_USAGE_ARGS,
    DEFAULT_GEMINI_USAGE_COMMAND,
    DEFAULT_GEMINI_USAGE_GROUP,
)
from .x_posts import (
    DEFAULT_X_ANNOUNCEMENT_AI_RESET_ACCOUNTS,
    DEFAULT_X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES,
    parse_x_handles,
)

type ChatRef = int | str

CONFIG_TOML_NAME = "config/app-usage-reset.toml"
X_ANNOUNCEMENT_AI_RESET_CONFIG_TOML = "config/x-announcement-ai-reset.toml"


def parse_chat_ref(value: str) -> ChatRef:
    value = value.strip()
    if not value:
        raise NotificationConfigError(
            "Empty Telegram chat references are not allowed."
        )
    try:
        return int(value)
    except ValueError:
        return value


def _load_toml_config(
    dotenv_directory: Path | None,
    config_name: str = CONFIG_TOML_NAME,
) -> dict[str, Any]:
    config_path = (dotenv_directory or Path.cwd().resolve()) / config_name
    if not config_path.is_file():
        return {}
    try:
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise NotificationConfigError(
            f"Could not read {config_name}: {exc}"
        ) from exc
    return data if isinstance(data, dict) else {}


def _toml_value(
    data: dict[str, Any],
    section: str | None,
    key: str,
    *,
    config_name: str = CONFIG_TOML_NAME,
) -> Any:
    if section is None:
        return data.get(key)
    table = data.get(section)
    if table is None:
        return None
    if not isinstance(table, dict):
        raise NotificationConfigError(
            f"[{section}] in {config_name} must be a table."
        )
    return table.get(key)


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise NotificationConfigError(f"Environment variable {name} is missing.")
    return value


def _string(
    name: str,
    default: str,
    *,
    toml_value: Any = None,
    config_name: str = CONFIG_TOML_NAME,
) -> str:
    raw = os.getenv(name)
    if raw is not None and raw.strip():
        return raw.strip()
    if toml_value is not None:
        if not isinstance(toml_value, str):
            raise NotificationConfigError(
                f"{name} in {config_name} must be a string."
            )
        if toml_value.strip():
            return toml_value.strip()
    return default


def _number(
    name: str,
    default: float,
    *,
    minimum: float = 0.0,
    toml_value: Any = None,
    config_name: str = CONFIG_TOML_NAME,
) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        if toml_value is not None:
            if isinstance(toml_value, bool) or not isinstance(toml_value, (int, float)):
                raise NotificationConfigError(
                    f"{name} in {config_name} must be a number."
                )
            value = float(toml_value)
            if not math.isfinite(value) or value < minimum:
                raise NotificationConfigError(
                    f"{name} must be at least {minimum:g}."
                )
            return value
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise NotificationConfigError(f"{name} must be a number.") from exc
    if not math.isfinite(value) or value < minimum:
        raise NotificationConfigError(f"{name} must be at least {minimum:g}.")
    return value


def _integer(
    name: str,
    default: int,
    *,
    minimum: int = 0,
    toml_value: Any = None,
    config_name: str = CONFIG_TOML_NAME,
) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        if toml_value is not None:
            if isinstance(toml_value, bool) or not isinstance(toml_value, int):
                raise NotificationConfigError(
                    f"{name} in {config_name} must be an integer."
                )
            if toml_value < minimum:
                raise NotificationConfigError(
                    f"{name} must be at least {minimum}."
                )
            return toml_value
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise NotificationConfigError(f"{name} must be an integer.") from exc
    if value < minimum:
        raise NotificationConfigError(f"{name} must be at least {minimum}.")
    return value


def _bool(
    name: str,
    default: bool,
    *,
    toml_value: Any = None,
    config_name: str = CONFIG_TOML_NAME,
) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        if toml_value is not None:
            if not isinstance(toml_value, bool):
                raise NotificationConfigError(
                    f"{name} in {config_name} must be a boolean."
                )
            return toml_value
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise NotificationConfigError(f"{name} must be a boolean.")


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
    config_name: str = CONFIG_TOML_NAME,
) -> Path:
    path = Path(_string(name, default, toml_value=toml_value, config_name=config_name))
    if path.is_absolute():
        return path

    current_directory = Path.cwd().resolve()
    if dotenv_directory is None:
        raise NotificationConfigError(
            f"{name} is relative ({path}), but no .env was found in "
            f"{current_directory}. Run the command from the directory containing "
            ".env or use an absolute path."
        )
    if current_directory != dotenv_directory:
        raise NotificationConfigError(
            f"{name} is relative ({path}), but the loaded .env is in "
            f"{dotenv_directory}. Run the command from that directory or use an "
            "absolute path."
        )
    return path


def _cli_command(
    executable_env: str,
    command_env: str,
    *,
    executable_args: tuple[str, ...],
    default_command: tuple[str, ...],
    executable_toml_value: Any = None,
    command_toml_value: Any = None,
    config_name: str = CONFIG_TOML_NAME,
) -> tuple[str, ...]:
    executable = _string(
        executable_env, "", toml_value=executable_toml_value, config_name=config_name
    )
    if executable:
        return executable, *executable_args

    raw = _string(
        command_env, "", toml_value=command_toml_value, config_name=config_name
    )
    if not raw:
        return default_command
    try:
        command = tuple(shlex.split(raw))
    except ValueError as exc:
        raise NotificationConfigError(
            f"{command_env} contains invalid quotes."
        ) from exc
    if not command:
        raise NotificationConfigError(f"{command_env} must not be empty.")
    return command


def _app_server_command(
    toml_data: dict[str, Any], *, config_name: str = CONFIG_TOML_NAME
) -> tuple[str, ...]:
    return _cli_command(
        "CODEX_APP_SERVER_EXECUTABLE",
        "CODEX_APP_SERVER_COMMAND",
        executable_args=("app-server",),
        default_command=("codex", "app-server"),
        executable_toml_value=_toml_value(
            toml_data, "codex", "app_server_executable", config_name=config_name
        ),
        command_toml_value=_toml_value(
            toml_data, "codex", "app_server_command", config_name=config_name
        ),
        config_name=config_name,
    )


def _gemini_usage_command(
    toml_data: dict[str, Any], *, config_name: str = CONFIG_TOML_NAME
) -> tuple[str, ...]:
    return _cli_command(
        "GEMINI_USAGE_EXECUTABLE",
        "GEMINI_USAGE_COMMAND",
        executable_args=DEFAULT_GEMINI_USAGE_ARGS,
        default_command=DEFAULT_GEMINI_USAGE_COMMAND,
        executable_toml_value=_toml_value(
            toml_data, "gemini", "usage_executable", config_name=config_name
        ),
        command_toml_value=_toml_value(
            toml_data, "gemini", "usage_command", config_name=config_name
        ),
        config_name=config_name,
    )


def _sibling_state_path(
    env_name: str,
    filename: str,
    base_state_path: Path,
    dotenv_directory: Path | None,
    *,
    toml_value: Any = None,
    config_name: str = CONFIG_TOML_NAME,
) -> Path:
    if os.getenv(env_name, "").strip() or (
        isinstance(toml_value, str) and toml_value.strip()
    ):
        return _runtime_path(
            env_name,
            f"data/{filename}",
            dotenv_directory,
            toml_value=toml_value,
            config_name=config_name,
        )
    if toml_value is not None and not isinstance(toml_value, str):
        raise NotificationConfigError(
            f"{env_name} in {config_name} must be a string."
        )
    return base_state_path.parent / filename


def _x_announcement_ai_reset_accounts(
    toml_data: dict[str, Any], *, config_name: str = CONFIG_TOML_NAME
) -> tuple[str, ...]:
    raw_env = os.getenv("X_ANNOUNCEMENT_AI_RESET_ACCOUNTS", "").strip()
    if raw_env:
        source = raw_env
    else:
        toml_accounts = _toml_value(
            toml_data,
            "x_announcement_ai_reset",
            "accounts",
            config_name=config_name,
        )
        if toml_accounts is None:
            return DEFAULT_X_ANNOUNCEMENT_AI_RESET_ACCOUNTS
        if not isinstance(toml_accounts, list) or not all(
            isinstance(item, str) for item in toml_accounts
        ):
            raise NotificationConfigError(
                f"accounts in [x_announcement_ai_reset] ({config_name}) "
                "must be a list of channel handles."
            )
        source = ",".join(toml_accounts)
    try:
        handles = parse_x_handles(source)
    except ValueError as exc:
        raise NotificationConfigError(str(exc)) from exc
    if not handles:
        raise NotificationConfigError(
            "X_ANNOUNCEMENT_AI_RESET_ACCOUNTS must contain at least one valid handle."
        )
    return handles


def _x_announcement_ai_reset_rss_url_template(
    toml_data: dict[str, Any], *, config_name: str = CONFIG_TOML_NAME
) -> str | None:
    raw = _string(
        "X_ANNOUNCEMENT_AI_RESET_RSS_URL_TEMPLATE",
        "",
        toml_value=_toml_value(
            toml_data,
            "x_announcement_ai_reset",
            "rss_url_template",
            config_name=config_name,
        ),
        config_name=config_name,
    )
    if not raw:
        return None
    if not raw.startswith(("http://", "https://")) or "{handle}" not in raw:
        raise NotificationConfigError(
            "X_ANNOUNCEMENT_AI_RESET_RSS_URL_TEMPLATE must start with http:// or "
            "https:// and contain '{handle}'."
        )
    return raw


@dataclass(frozen=True, slots=True)
class NotificationConfig:
    bot_token: str
    target_chat: ChatRef
    codex_app_server_command: tuple[str, ...]
    codex_rate_limit_id: str
    codex_poll_seconds: float
    state_path: Path
    log_path: Path
    log_level: str
    gemini_enabled: bool = True
    gemini_usage_command: tuple[str, ...] = DEFAULT_GEMINI_USAGE_COMMAND
    gemini_usage_group: str = DEFAULT_GEMINI_USAGE_GROUP
    gemini_poll_seconds: float = 900.0
    gemini_state_path: Path = Path("data/gemini-rate-limit.json")
    x_announcement_ai_reset_accounts: tuple[str, ...] = (
        DEFAULT_X_ANNOUNCEMENT_AI_RESET_ACCOUNTS
    )
    x_announcement_ai_reset_poll_minutes: int = (
        DEFAULT_X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES
    )
    x_announcement_ai_reset_state_path: Path = Path("data/x-announcement-ai-reset.json")
    x_api_bearer_token: str | None = None
    x_announcement_ai_reset_rss_url_template: str | None = None

    @classmethod
    def from_env(cls, *, config_file: str = CONFIG_TOML_NAME) -> "NotificationConfig":
        dotenv_directory = _load_environment()
        toml_data = _load_toml_config(dotenv_directory, config_file)
        state_path = _runtime_path(
            "CODEX_NOTIFICATION_STATE",
            "data/codex-rate-limit.json",
            dotenv_directory,
            toml_value=_toml_value(
                toml_data, "codex", "state_path", config_name=config_file
            ),
            config_name=config_file,
        )
        log_path_toml = _toml_value(
            toml_data, None, "log_path", config_name=config_file
        )
        return cls(
            bot_token=_required("TELEGRAM_NOTIFICATION_BOT_TOKEN"),
            target_chat=parse_chat_ref(
                _required("TELEGRAM_GENERAL_NOTIFICATION_CHAT")
            ),
            codex_app_server_command=_app_server_command(
                toml_data, config_name=config_file
            ),
            codex_rate_limit_id=_string(
                "CODEX_RATE_LIMIT_ID",
                "codex",
                toml_value=_toml_value(
                    toml_data, "codex", "rate_limit_id", config_name=config_file
                ),
                config_name=config_file,
            ),
            codex_poll_seconds=_number(
                "CODEX_RATE_LIMIT_POLL_SECONDS",
                900.0,
                minimum=1.0,
                toml_value=_toml_value(
                    toml_data, "codex", "poll_seconds", config_name=config_file
                ),
                config_name=config_file,
            ),
            state_path=state_path,
            log_path=_runtime_path(
                "TELEGRAM_NOTIFICATION_LOG",
                "data/logs/telegram-notifications.log",
                dotenv_directory,
                toml_value=log_path_toml,
                config_name=config_file,
            ),
            log_level=(
                _string(
                    "LOG_LEVEL",
                    "INFO",
                    toml_value=_toml_value(
                        toml_data, None, "log_level", config_name=config_file
                    ),
                    config_name=config_file,
                ).upper()
                or "INFO"
            ),
            gemini_enabled=_bool(
                "GEMINI_MONITOR_ENABLED",
                True,
                toml_value=_toml_value(
                    toml_data, "gemini", "enabled", config_name=config_file
                ),
                config_name=config_file,
            ),
            gemini_usage_command=_gemini_usage_command(
                toml_data, config_name=config_file
            ),
            gemini_usage_group=_string(
                "GEMINI_USAGE_GROUP",
                DEFAULT_GEMINI_USAGE_GROUP,
                toml_value=_toml_value(
                    toml_data, "gemini", "usage_group", config_name=config_file
                ),
                config_name=config_file,
            ),
            gemini_poll_seconds=_number(
                "GEMINI_RATE_LIMIT_POLL_SECONDS",
                900.0,
                minimum=1.0,
                toml_value=_toml_value(
                    toml_data, "gemini", "poll_seconds", config_name=config_file
                ),
                config_name=config_file,
            ),
            gemini_state_path=_sibling_state_path(
                "GEMINI_NOTIFICATION_STATE",
                "gemini-rate-limit.json",
                state_path,
                dotenv_directory,
                toml_value=_toml_value(
                    toml_data, "gemini", "state_path", config_name=config_file
                ),
                config_name=config_file,
            ),
            x_announcement_ai_reset_accounts=_x_announcement_ai_reset_accounts(
                toml_data, config_name=config_file
            ),
            x_announcement_ai_reset_poll_minutes=_integer(
                "X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES",
                DEFAULT_X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES,
                minimum=1,
                toml_value=_toml_value(
                    toml_data,
                    "x_announcement_ai_reset",
                    "poll_minutes",
                    config_name=config_file,
                ),
                config_name=config_file,
            ),
            x_announcement_ai_reset_state_path=_sibling_state_path(
                "X_ANNOUNCEMENT_AI_RESET_STATE",
                "x-announcement-ai-reset.json",
                state_path,
                dotenv_directory,
                toml_value=_toml_value(
                    toml_data,
                    "x_announcement_ai_reset",
                    "state_path",
                    config_name=config_file,
                ),
                config_name=config_file,
            ),
            x_api_bearer_token=(os.getenv("X_API_BEARER_TOKEN", "").strip() or None),
            x_announcement_ai_reset_rss_url_template=(
                _x_announcement_ai_reset_rss_url_template(
                    toml_data, config_name=config_file
                )
            ),
        )

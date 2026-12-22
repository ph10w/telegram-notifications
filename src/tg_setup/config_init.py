"""Generate default non-sensitive module configuration files under `config/`."""

import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import SetupError

VOICE_FORWARDER_TEMPLATE = """\
# Non-sensitive runtime configuration for `tg-forwarder` and `tg-setup`.
# Private credentials and chat IDs belong in `.env` (gitignored).

log_level = "INFO"

[forwarder]
session_path = "data/telegram-monitor"
state_db = "data/forwarder.sqlite3"
entity_cache_limit = 500
initial_scan_limit = 100
min_voice_duration_seconds = 0
include_video_notes = false
duration_exempt_authors = []
"""

APP_USAGE_RESET_TEMPLATE = r"""# Non-sensitive runtime configuration for `tg-notification run` (Codex & Gemini).
# Private credentials and chat IDs belong in `.env` (gitignored).

log_level = "INFO"
log_path = "data/logs/telegram-notifications.log"

[codex]
app_server_executable = ""
app_server_command = "codex app-server"
rate_limit_id = "codex"
poll_seconds = 900
state_path = "data/codex-rate-limit.json"

[gemini]
enabled = true
usage_executable = ""
usage_command = "agy --settings '{\"modelProvider\":\"\"}' -p /usage --output-format json --print-timeout 15s"
usage_group = "Gemini Models"
poll_seconds = 900
state_path = "data/gemini-rate-limit.json"
"""

X_ANNOUNCEMENT_AI_RESET_TEMPLATE = """\
# Non-sensitive runtime configuration for `tg-notification x-announcement-ai-reset`.
# Private credentials and chat IDs belong in `.env` (gitignored).

log_level = "INFO"
log_path = "data/logs/telegram-notifications.log"

# `poll_minutes` configures the Raspberry Pi systemd timer (aligned to second :30).
[x_announcement_ai_reset]
accounts = [
    "thsottiaux",
    "_mohansolo",
    "antigravity",
    "OpenAIDevs",
    "ChatGPTapp",
    "GeminiApp",
]
poll_minutes = 5
state_path = "data/x-announcement-ai-reset.json"
rss_url_template = ""
"""

DEFAULT_CONFIG_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("config/voice-forwarder.toml", VOICE_FORWARDER_TEMPLATE),
    ("config/app-usage-reset.toml", APP_USAGE_RESET_TEMPLATE),
    ("config/x-announcement-ai-reset.toml", X_ANNOUNCEMENT_AI_RESET_TEMPLATE),
)


@dataclass(frozen=True, slots=True)
class ConfigInitResult:
    created: tuple[Path, ...]
    overwritten: tuple[Path, ...]
    skipped: tuple[Path, ...]


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary.write(content)
            temporary_path = Path(temporary.name)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def init_config_files(base_dir: Path, *, force: bool = False) -> ConfigInitResult:
    """Create default `config/*.toml` files under *base_dir*, skipping existing files unless *force*."""
    created: list[Path] = []
    overwritten: list[Path] = []
    skipped: list[Path] = []

    try:
        for relative_path, template in DEFAULT_CONFIG_TEMPLATES:
            target = base_dir / relative_path
            existed = target.is_file()
            if existed and not force:
                skipped.append(target)
                continue
            _write_text_atomic(target, template)
            if existed:
                overwritten.append(target)
            else:
                created.append(target)
    except OSError as exc:
        raise SetupError(f"Could not create configuration files: {exc}") from exc

    return ConfigInitResult(
        created=tuple(created),
        overwritten=tuple(overwritten),
        skipped=tuple(skipped),
    )

"""Shared atomic JSON persistence and ISO timestamp helpers."""

import json
import tempfile
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any


def write_text_atomic(path: Path, contents: str) -> None:
    """Write ``contents`` to ``path`` atomically with cleanup on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary.write(contents)
            temporary_path = Path(temporary.name)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def load_json_dict(path: Path) -> dict[str, Any]:
    """Load a JSON object from ``path``, returning ``{}`` on missing/invalid files."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_json_dict(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write ``payload`` as pretty-printed JSON."""
    write_text_atomic(
        path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )


def format_state_timestamp(value: int | float | None) -> int | str | None:
    """Format a POSIX timestamp as local ISO-8601 string with seconds precision."""
    if value is None:
        return None
    try:
        return (
            datetime.fromtimestamp(int(value))
            .astimezone()
            .isoformat(timespec="seconds")
        )
    except (OSError, OverflowError, ValueError):
        return int(value)


def parse_state_timestamp(value: object) -> int | None:
    """Parse an integer or ISO-8601 string timestamp back to whole seconds."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value).timestamp())
        except ValueError:
            return None
    return None

"""Shared rate-limit models, reader protocols, and payload parsers."""

import math
from dataclasses import dataclass
from typing import Any, Protocol

FIVE_HOUR_WINDOW_MINUTES = 300
WEEKLY_WINDOW_MINUTES = 10_080


@dataclass(frozen=True, slots=True)
class RateLimitSnapshot:
    limit_id: str
    used_percent: float
    window_duration_minutes: int | None
    resets_at: int | None


@dataclass(frozen=True, slots=True)
class RateLimitWindow:
    name: str
    used_percent: float
    window_duration_minutes: int | None
    resets_at: int | None


class RateLimitReader(Protocol):
    async def read_rate_limits(self) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class AccountRateLimitResult:
    account_id: str
    payload: dict[str, Any]
    account_email: str | None = None


class AccountRateLimitReader(Protocol):
    async def read_all_rate_limits(self) -> tuple[AccountRateLimitResult, ...]: ...


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


def extract_rate_limit_windows(
    payload: object, *, limit_id: str = "codex"
) -> tuple[RateLimitWindow, ...]:
    if not isinstance(payload, dict):
        return ()

    buckets = payload.get("rateLimitsByLimitId")
    if isinstance(buckets, dict):
        bucket = buckets.get(limit_id)
    else:
        bucket = payload.get("rateLimits")
        if isinstance(bucket, dict) and bucket.get("limitId") not in (None, limit_id):
            return ()
    if not isinstance(bucket, dict):
        return ()

    windows: list[RateLimitWindow] = []
    for name in ("primary", "secondary"):
        window = bucket.get(name)
        if not isinstance(window, dict):
            continue
        used_percent = _number(window.get("usedPercent"))
        if used_percent is None or not 0 <= used_percent <= 100:
            continue
        duration_value = _number(window.get("windowDurationMins"))
        duration = int(duration_value) if duration_value is not None else None
        reset_value = _number(window.get("resetsAt"))
        windows.append(
            RateLimitWindow(
                name=name,
                used_percent=used_percent,
                window_duration_minutes=duration,
                resets_at=int(reset_value) if reset_value is not None else None,
            )
        )
    return tuple(windows)


def extract_rate_limit_snapshot(
    payload: object,
    *,
    limit_id: str = "codex",
    window_minutes: int = FIVE_HOUR_WINDOW_MINUTES,
) -> RateLimitSnapshot | None:
    for window in extract_rate_limit_windows(payload, limit_id=limit_id):
        if window.window_duration_minutes == window_minutes:
            return RateLimitSnapshot(
                limit_id=limit_id,
                used_percent=window.used_percent,
                window_duration_minutes=window.window_duration_minutes,
                resets_at=window.resets_at,
            )
    return None

"""Pure reset-detection rules and notification message formatters."""

import logging
import math
from datetime import datetime

from .rate_limits import (
    FIVE_HOUR_WINDOW_MINUTES,
    RateLimitSnapshot,
    RateLimitWindow,
    WEEKLY_WINDOW_MINUTES,
)

FIVE_HOUR_PRE_RESET_SECONDS = 900
WEEKLY_PRE_RESET_SECONDS = 1_200
DEFAULT_PRE_RESET_SECONDS = 300
FIVE_HOUR_RESET_GRACE_HOURS = 1
WEEKLY_RESET_GRACE_HOURS = 18
ACCOUNT_ID_DISPLAY_LENGTH = 8


def reset_detected(
    previous: RateLimitSnapshot | None, current: RateLimitSnapshot
) -> bool:
    if previous is None:
        return False
    if previous.used_percent < 100 or current.used_percent >= previous.used_percent:
        return False
    if (
        previous.resets_at is not None
        and current.resets_at is not None
        and previous.resets_at == current.resets_at
    ):
        return False
    return True


def window_description(snapshot: RateLimitSnapshot, *, fallback_label: str) -> str:
    if snapshot.window_duration_minutes == FIVE_HOUR_WINDOW_MINUTES:
        return "5-hour usage window"
    if snapshot.window_duration_minutes == WEEKLY_WINDOW_MINUTES:
        return "weekly usage window"
    return f"{fallback_label} usage window"


def reset_message(
    snapshot: RateLimitSnapshot,
    *,
    service_name: str,
    fallback_label: str,
    logger: logging.Logger,
) -> str:
    available_percent = max(0.0, 100.0 - snapshot.used_percent)
    message = (
        f"The {window_description(snapshot, fallback_label=fallback_label)} "
        f"for {service_name} has been reset.\n"
        f"Current usage: {snapshot.used_percent:g}% "
        f"({available_percent:g}% available)."
    )
    if snapshot.resets_at is not None:
        try:
            next_reset = datetime.fromtimestamp(snapshot.resets_at).astimezone()
        except (OSError, OverflowError, ValueError):
            logger.warning(
                "Invalid %s reset timestamp: %s", fallback_label, snapshot.resets_at
            )
        else:
            message += f"\nNext reset: {next_reset:%Y-%m-%d %H:%M:%S %Z}"
    return message


def pre_reset_message(
    snapshot: RateLimitSnapshot,
    *,
    now: float | None = None,
    service_name: str,
    fallback_label: str,
) -> str:
    if now is not None and snapshot.resets_at is not None:
        minutes = max(1, math.ceil((snapshot.resets_at - now) / 60))
    else:
        minutes = pre_reset_seconds(snapshot) // 60
    unit = "minute" if minutes == 1 else "minutes"
    return (
        f"The {window_description(snapshot, fallback_label=fallback_label)} "
        f"for {service_name} is expected to reset in {minutes} {unit}.\n"
        f"Current usage: {snapshot.used_percent:g}%."
    )


def scheduled_reset_message(
    snapshot: RateLimitSnapshot,
    *,
    service_name: str,
    fallback_label: str,
) -> str:
    return (
        f"The {window_description(snapshot, fallback_label=fallback_label)} "
        f"for {service_name} is now resetting according to the "
        "last recorded reset timestamp. The next poll will confirm the current usage."
    )


def reset_relevant(snapshot: RateLimitSnapshot) -> bool:
    """Only schedule reset work after the current window has been used."""
    return snapshot.used_percent > 0


def weekly_capacity_exhausted(snapshot: RateLimitSnapshot | None) -> bool:
    """A five-hour reset is meaningless while the weekly quota is used up."""
    return snapshot is not None and snapshot.used_percent >= 100


def reset_notification_is_timely(snapshot: RateLimitSnapshot, now: float) -> bool:
    grace_hours = (
        WEEKLY_RESET_GRACE_HOURS
        if snapshot.window_duration_minutes == WEEKLY_WINDOW_MINUTES
        else FIVE_HOUR_RESET_GRACE_HOURS
    )
    return (
        snapshot.resets_at is None
        or now <= snapshot.resets_at + grace_hours * 3_600
    )


def pre_reset_seconds(snapshot: RateLimitSnapshot) -> int:
    if snapshot.window_duration_minutes == FIVE_HOUR_WINDOW_MINUTES:
        return FIVE_HOUR_PRE_RESET_SECONDS
    if snapshot.window_duration_minutes == WEEKLY_WINDOW_MINUTES:
        return WEEKLY_PRE_RESET_SECONDS
    return DEFAULT_PRE_RESET_SECONDS


def window_name(window: RateLimitWindow) -> str:
    if window.window_duration_minutes == FIVE_HOUR_WINDOW_MINUTES:
        return "5-hour window"
    if window.window_duration_minutes == WEEKLY_WINDOW_MINUTES:
        return "Weekly window"
    if window.name == "primary":
        return "Primary usage window"
    return "Secondary usage window"


def window_state_key(window_minutes: int) -> str:
    if window_minutes == FIVE_HOUR_WINDOW_MINUTES:
        return "five_hour"
    if window_minutes == WEEKLY_WINDOW_MINUTES:
        return "weekly"
    return f"{window_minutes}_minutes"


def format_window_status(window: RateLimitWindow) -> str:
    available_percent = max(0.0, 100.0 - window.used_percent)
    status = (
        f"{window_name(window)}: {window.used_percent:g}% used, "
        f"{available_percent:g}% available"
    )
    if window.resets_at is None:
        return status
    try:
        reset_at = datetime.fromtimestamp(window.resets_at).astimezone()
    except (OSError, OverflowError, ValueError):
        return status
    return f"{status}, Reset: {reset_at:%Y-%m-%d %H:%M:%S %Z}"


def display_account_id(account_id: str) -> str:
    if len(account_id) <= ACCOUNT_ID_DISPLAY_LENGTH:
        return account_id
    return f"{account_id[:ACCOUNT_ID_DISPLAY_LENGTH]}…"

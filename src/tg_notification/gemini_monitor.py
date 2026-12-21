"""Gemini Models rate-limit monitor powered by the local Antigravity CLI."""

import logging
import time
from pathlib import Path
from typing import Any

from .errors import GeminiAuthRequiredError, GeminiUsageError
from .gemini_usage import DEFAULT_GEMINI_USAGE_GROUP
from .json_state import format_state_timestamp
from .rate_limit_monitor import RateLimitMonitor
from .rate_limits import (
    FIVE_HOUR_WINDOW_MINUTES,
    RateLimitReader,
    WEEKLY_WINDOW_MINUTES,
)
from .sinks import NotificationSink

LOGGER = logging.getLogger(__name__)
AUTH_REQUIRED_NOTIFIED_KEY = "auth_required_notified_at"
CONSECUTIVE_ERRORS_KEY = "consecutive_errors"
ERROR_ALERT_NOTIFIED_KEY = "error_alert_notified_at"
CONSECUTIVE_ERROR_ALERT_THRESHOLD = 4


def _auth_required_message() -> str:
    return (
        "Gemini-Nutzung\n\n"
        "Die lokale Anmeldung bei der Antigravity-CLI (agy) fehlt oder ist "
        "abgelaufen. Bitte melde dich einmal neu an, damit die "
        "Gemini-Benachrichtigungen wieder funktionieren:\n\n"
        'PowerShell: agy --settings \'{"modelProvider":""}\' -p "/usage" '
        "--output-format json\n"
        'cmd.exe: agy --settings "{\\"modelProvider\\":\\"\\"}" -p "/usage" '
        "--output-format json"
    )


def _persistent_error_message(error_count: int, detail: str) -> str:
    return (
        "Gemini-Nutzung\n\n"
        f"Die Gemini-Nutzungsabfrage über die Antigravity-CLI ist {error_count}× "
        f"in Folge fehlgeschlagen.\nLetzter Fehler: {detail}"
    )


class GeminiRateLimitMonitor(RateLimitMonitor):
    """Monitor 5-hour and weekly Gemini model quotas using the local Antigravity CLI."""

    def __init__(
        self,
        reader: RateLimitReader,
        sink: NotificationSink,
        *,
        state_path: Path,
        group_name: str = DEFAULT_GEMINI_USAGE_GROUP,
        limit_id: str = "gemini",
        window_minutes: int = FIVE_HOUR_WINDOW_MINUTES,
        poll_seconds: float = 900.0,
        additional_window_minutes: tuple[int, ...] = (WEEKLY_WINDOW_MINUTES,),
        error_alert_threshold: int = CONSECUTIVE_ERROR_ALERT_THRESHOLD,
    ) -> None:
        self._error_alert_threshold = max(1, error_alert_threshold)
        super().__init__(
            reader,
            sink,
            state_path=state_path,
            rate_limit_id=limit_id,
            service_name=group_name,
            notification_title="Gemini-Nutzung",
            log_label="Gemini",
            window_minutes=window_minutes,
            poll_seconds=poll_seconds,
            additional_window_minutes=additional_window_minutes,
            logger=LOGGER,
        )

    async def check_once(self, *, report_limits: bool = False) -> bool:
        state_before = self._state.load_document()
        had_auth_issue = state_before.get(AUTH_REQUIRED_NOTIFIED_KEY) is not None
        had_error_issue = (
            state_before.get(ERROR_ALERT_NOTIFIED_KEY) is not None
            or self._consecutive_errors(state_before) > 0
        )
        should_report = report_limits or had_auth_issue or had_error_issue
        try:
            notified = await super().check_once(report_limits=should_report)
        except GeminiAuthRequiredError as exc:
            LOGGER.warning("Gemini-Nutzungsabfrage fehlgeschlagen: %s", exc)
            return await self._notify_auth_required_once()
        except GeminiUsageError as exc:
            LOGGER.warning("Gemini-Nutzungsabfrage fehlgeschlagen: %s", exc)
            return await self._record_error_and_maybe_alert(str(exc))
        if had_auth_issue or had_error_issue:
            LOGGER.info("Gemini-Nutzungsabfrage erfolgreich wiederhergestellt.")
            self._clear_error_state()
        return notified

    def _stale_state_paused(self) -> bool:
        """Pause scheduled notifications from stale snapshots while auth is broken."""
        return self._state.load_document().get(AUTH_REQUIRED_NOTIFIED_KEY) is not None

    def _seconds_until_any_scheduled_notification(self) -> float | None:
        if self._stale_state_paused():
            return None
        return super()._seconds_until_any_scheduled_notification()

    def _seconds_until_any_confirmation_poll(self) -> float | None:
        if self._stale_state_paused():
            return None
        return super()._seconds_until_any_confirmation_poll()

    async def _send_due_scheduled_notifications(self) -> bool:
        if self._stale_state_paused():
            return False
        return await super()._send_due_scheduled_notifications()

    async def _notify_auth_required_once(self) -> bool:
        payload = self._state.load_document()
        if payload.get(AUTH_REQUIRED_NOTIFIED_KEY) is not None:
            return False
        if not await self._safe_send_text(_auth_required_message()):
            return False
        payload[AUTH_REQUIRED_NOTIFIED_KEY] = format_state_timestamp(time.time())
        self._state.save_document(payload)
        return True

    async def _record_error_and_maybe_alert(self, detail: str) -> bool:
        payload = self._state.load_document()
        count = self._consecutive_errors(payload) + 1
        payload[CONSECUTIVE_ERRORS_KEY] = count
        sent = False
        if (
            count >= self._error_alert_threshold
            and payload.get(ERROR_ALERT_NOTIFIED_KEY) is None
        ):
            if await self._safe_send_text(_persistent_error_message(count, detail)):
                payload[ERROR_ALERT_NOTIFIED_KEY] = format_state_timestamp(time.time())
                sent = True
        self._state.save_document(payload)
        return sent

    def _clear_error_state(self) -> None:
        payload = self._state.load_document()
        removed = False
        for key in (
            AUTH_REQUIRED_NOTIFIED_KEY,
            CONSECUTIVE_ERRORS_KEY,
            ERROR_ALERT_NOTIFIED_KEY,
        ):
            if key in payload:
                payload.pop(key, None)
                removed = True
        if removed:
            self._state.save_document(payload)

    @staticmethod
    def _consecutive_errors(payload: dict[str, Any]) -> int:
        raw = payload.get(CONSECUTIVE_ERRORS_KEY)
        if isinstance(raw, bool) or not isinstance(raw, int):
            return 0
        return max(0, raw)

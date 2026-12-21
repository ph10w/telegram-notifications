"""Gemini Models single- and multi-account monitors powered by Antigravity CLI."""

import inspect
import logging
import time
from pathlib import Path
from typing import Any

from tg_api.errors import TelegramApiError

from .errors import GeminiAuthRequiredError, GeminiUsageError
from .gemini_usage import DEFAULT_GEMINI_USAGE_GROUP
from .json_state import format_state_timestamp, load_json_dict, save_json_dict
from .rate_limit_monitor import (
    RateLimitMonitor,
    format_window_status,
    run_polling_loop,
)
from .rate_limits import (
    AccountRateLimitResult,
    FIVE_HOUR_WINDOW_MINUTES,
    RateLimitReader,
    WEEKLY_WINDOW_MINUTES,
    extract_rate_limit_windows,
)
from .sinks import NotificationSink

LOGGER = logging.getLogger(__name__)
AUTH_REQUIRED_NOTIFIED_KEY = "auth_required_notified_at"
CONSECUTIVE_ERRORS_KEY = "consecutive_errors"
ERROR_ALERT_NOTIFIED_KEY = "error_alert_notified_at"
CONSECUTIVE_ERROR_ALERT_THRESHOLD = 4
DEFAULT_GEMINI_ACCOUNT_ID = "default"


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


async def _safe_send_alert(sink: NotificationSink, text: str) -> bool:
    try:
        await sink.send_text(text)
    except TelegramApiError as exc:
        LOGGER.warning(
            "Telegram-Benachrichtigung für Gemini fehlgeschlagen: %s", exc
        )
        return False
    return True


def _consecutive_errors(payload: dict[str, Any]) -> int:
    raw = payload.get(CONSECUTIVE_ERRORS_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return max(0, raw)


class _GeminiErrorTracker:
    """Persist top-level auth-loss and consecutive-error alert markers."""

    def __init__(
        self,
        state_path: Path,
        sink: NotificationSink,
        *,
        error_alert_threshold: int,
    ) -> None:
        self._state_path = state_path
        self._sink = sink
        self._error_alert_threshold = max(1, error_alert_threshold)

    def load_state(self) -> dict[str, Any]:
        return load_json_dict(self._state_path)

    def has_active_issue(self, payload: dict[str, Any]) -> tuple[bool, bool]:
        had_auth_issue = payload.get(AUTH_REQUIRED_NOTIFIED_KEY) is not None
        had_error_issue = (
            payload.get(ERROR_ALERT_NOTIFIED_KEY) is not None
            or _consecutive_errors(payload) > 0
        )
        return had_auth_issue, had_error_issue

    def auth_paused(self) -> bool:
        return self.load_state().get(AUTH_REQUIRED_NOTIFIED_KEY) is not None

    async def notify_auth_required_once(self) -> bool:
        payload = self.load_state()
        if payload.get(AUTH_REQUIRED_NOTIFIED_KEY) is not None:
            return False
        if not await _safe_send_alert(self._sink, _auth_required_message()):
            return False
        payload[AUTH_REQUIRED_NOTIFIED_KEY] = format_state_timestamp(time.time())
        save_json_dict(self._state_path, payload)
        return True

    async def record_error_and_maybe_alert(self, detail: str) -> bool:
        payload = self.load_state()
        count = _consecutive_errors(payload) + 1
        payload[CONSECUTIVE_ERRORS_KEY] = count
        sent = False
        if (
            count >= self._error_alert_threshold
            and payload.get(ERROR_ALERT_NOTIFIED_KEY) is None
        ):
            if await _safe_send_alert(
                self._sink, _persistent_error_message(count, detail)
            ):
                payload[ERROR_ALERT_NOTIFIED_KEY] = format_state_timestamp(time.time())
                sent = True
        save_json_dict(self._state_path, payload)
        return sent

    def clear_error_state(self) -> None:
        payload = self.load_state()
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
            save_json_dict(self._state_path, payload)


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
        account_id: str | None = None,
        account_email: str | None = None,
    ) -> None:
        self._error_tracker = _GeminiErrorTracker(
            state_path, sink, error_alert_threshold=error_alert_threshold
        )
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
            account_id=account_id,
            account_email=account_email,
            logger=LOGGER,
        )

    def _notification_prefix(self) -> str:
        if (
            self._account_id == DEFAULT_GEMINI_ACCOUNT_ID
            and self._account_email is None
        ):
            return f"{self._notification_title}\n\n"
        return super()._notification_prefix()

    async def check_once(self, *, report_limits: bool = False) -> bool:
        had_auth_issue, had_error_issue = self._error_tracker.has_active_issue(
            self._error_tracker.load_state()
        )
        should_report = report_limits or had_auth_issue or had_error_issue
        try:
            notified = await super().check_once(report_limits=should_report)
        except GeminiAuthRequiredError as exc:
            LOGGER.warning("Gemini-Nutzungsabfrage fehlgeschlagen: %s", exc)
            return await self._error_tracker.notify_auth_required_once()
        except GeminiUsageError as exc:
            LOGGER.warning("Gemini-Nutzungsabfrage fehlgeschlagen: %s", exc)
            return await self._error_tracker.record_error_and_maybe_alert(str(exc))
        if had_auth_issue or had_error_issue:
            LOGGER.info("Gemini-Nutzungsabfrage erfolgreich wiederhergestellt.")
            self._error_tracker.clear_error_state()
        return notified

    def _seconds_until_any_scheduled_notification(self) -> float | None:
        if self._error_tracker.auth_paused():
            return None
        return super()._seconds_until_any_scheduled_notification()

    def _seconds_until_any_confirmation_poll(self) -> float | None:
        if self._error_tracker.auth_paused():
            return None
        return super()._seconds_until_any_confirmation_poll()

    async def _send_due_scheduled_notifications(self) -> bool:
        if self._error_tracker.auth_paused():
            return False
        return await super()._send_due_scheduled_notifications()


class MultiAccountGeminiRateLimitMonitor:
    """Poll the signed-in Gemini account while keeping every account state isolated.

    Only the currently signed-in account is polled. Notification timers of the
    other saved accounts keep running from their stored reset timestamps.
    """

    def __init__(
        self,
        reader: RateLimitReader,
        sink: NotificationSink,
        *,
        state_path: Path,
        group_name: str = DEFAULT_GEMINI_USAGE_GROUP,
        limit_id: str = "gemini",
        poll_seconds: float = 900.0,
        error_alert_threshold: int = CONSECUTIVE_ERROR_ALERT_THRESHOLD,
    ) -> None:
        self._reader = reader
        self._sink = sink
        self._state_path = state_path
        self._group_name = group_name
        self._limit_id = limit_id
        self._poll_seconds = poll_seconds
        self._error_alert_threshold = max(1, error_alert_threshold)
        self._error_tracker = _GeminiErrorTracker(
            state_path, sink, error_alert_threshold=self._error_alert_threshold
        )
        self._monitors: dict[str, GeminiRateLimitMonitor] = {}

    def _ensure_saved_account_monitors(self) -> None:
        accounts = self._error_tracker.load_state().get("accounts")
        if not isinstance(accounts, dict):
            return
        for account_id, entry in accounts.items():
            if not isinstance(account_id, str) or not account_id.strip():
                continue
            if not isinstance(entry, dict):
                continue
            email = entry.get("email")
            cleaned_email = (
                email.strip() if isinstance(email, str) and email.strip() else None
            )
            self._monitor_for(account_id, cleaned_email)

    async def run(self) -> None:
        LOGGER.info(
            "Mehrkonto-Gemini-Nutzungsmonitor gestartet; Abfrage alle %g Sekunden.",
            self._poll_seconds,
        )
        self._ensure_saved_account_monitors()
        await run_polling_loop(
            poll_seconds=self._poll_seconds,
            check_once=self.check_once,
            next_notification_delay=self._next_notification_delay,
            next_confirmation_delay=self._next_confirmation_delay,
            send_due_notifications=self._send_due_notifications,
            confirmation_poll_due=self._confirmation_poll_due,
            mark_confirmation_polled=self._mark_confirmation_polled,
        )

    def _next_notification_delay(self) -> float | None:
        if self._error_tracker.auth_paused():
            return None
        delays = [
            delay
            for monitor in self._monitors.values()
            if (delay := monitor._seconds_until_any_scheduled_notification())
            is not None
        ]
        return min(delays) if delays else None

    def _next_confirmation_delay(self) -> float | None:
        if self._error_tracker.auth_paused():
            return None
        delays = [
            delay
            for monitor in self._monitors.values()
            if (delay := monitor._seconds_until_any_confirmation_poll()) is not None
        ]
        return min(delays) if delays else None

    async def _send_due_notifications(self) -> bool:
        if self._error_tracker.auth_paused():
            return False
        sent = False
        for monitor in self._monitors.values():
            sent = await monitor._send_due_scheduled_notifications() or sent
        return sent

    def _confirmation_poll_due(self) -> bool:
        if self._error_tracker.auth_paused():
            return False
        return any(
            monitor._reset_confirmation_poll_due()
            for monitor in self._monitors.values()
        )

    def _mark_confirmation_polled(self) -> None:
        for monitor in self._monitors.values():
            monitor._mark_reset_confirmation_polled()

    async def _read_active_results(self) -> tuple[AccountRateLimitResult, ...]:
        multi_reader = getattr(self._reader, "read_active_rate_limits", None)
        if inspect.iscoroutinefunction(multi_reader):
            return await multi_reader()
        payload = await self._reader.read_rate_limits()
        return (AccountRateLimitResult(DEFAULT_GEMINI_ACCOUNT_ID, payload, None),)

    async def check_once(self, *, report_limits: bool = False) -> bool:
        self._ensure_saved_account_monitors()
        had_auth_issue, had_error_issue = self._error_tracker.has_active_issue(
            self._error_tracker.load_state()
        )
        should_report = report_limits or had_auth_issue or had_error_issue
        try:
            results = await self._read_active_results()
        except GeminiAuthRequiredError as exc:
            LOGGER.warning("Gemini-Nutzungsabfrage fehlgeschlagen: %s", exc)
            return await self._error_tracker.notify_auth_required_once()
        except GeminiUsageError as exc:
            LOGGER.warning("Gemini-Nutzungsabfrage fehlgeschlagen: %s", exc)
            return await self._error_tracker.record_error_and_maybe_alert(str(exc))

        notified_now = False
        for result in results:
            account_label = result.account_email or result.account_id
            if should_report:
                windows = extract_rate_limit_windows(
                    result.payload, limit_id=self._limit_id
                )
                if windows:
                    LOGGER.info(
                        "Gemini-Nutzungsstand beim Start für Konto %s:\n%s",
                        account_label,
                        "\n".join(format_window_status(window) for window in windows),
                    )
                else:
                    LOGGER.warning(
                        "Beim Start wurden für Konto %s keine lesbaren "
                        "Gemini-Nutzungsfenster geliefert.",
                        account_label,
                    )
            monitor = self._monitor_for(result.account_id, result.account_email)
            notified_now = await monitor.observe(result.payload) or notified_now

        if had_auth_issue or had_error_issue:
            LOGGER.info("Gemini-Nutzungsabfrage erfolgreich wiederhergestellt.")
            self._error_tracker.clear_error_state()
        return notified_now

    def _monitor_for(
        self, account_id: str, account_email: str | None = None
    ) -> GeminiRateLimitMonitor:
        monitor = self._monitors.get(account_id)
        if monitor is None:
            monitor = GeminiRateLimitMonitor(
                self._reader,
                self._sink,
                state_path=self._state_path,
                group_name=self._group_name,
                limit_id=self._limit_id,
                poll_seconds=self._poll_seconds,
                error_alert_threshold=self._error_alert_threshold,
                account_id=account_id,
                account_email=account_email,
            )
            self._monitors[account_id] = monitor
        else:
            monitor.set_account_email(account_email)
        return monitor

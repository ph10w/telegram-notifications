"""Codex-specific single- and multi-account rate-limit monitors."""

import logging
from pathlib import Path

from .codex_accounts import CodexAccountProfileStore
from .rate_limit_monitor import (
    NOTIFICATION_RETRY_SECONDS,
    RateLimitMonitor,
    RateLimitStateStore,
    format_window_status,
    run_polling_loop,
)
from .rate_limits import (
    AccountRateLimitReader,
    FIVE_HOUR_WINDOW_MINUTES,
    RateLimitReader,
    WEEKLY_WINDOW_MINUTES,
    extract_rate_limit_windows,
)
from .sinks import NotificationSink

LOGGER = logging.getLogger(__name__)

__all__ = [
    "CodexRateLimitMonitor",
    "MultiAccountCodexRateLimitMonitor",
    "NOTIFICATION_RETRY_SECONDS",
    "RateLimitStateStore",
    "WEEKLY_WINDOW_MINUTES",
]


class CodexRateLimitMonitor(RateLimitMonitor):
    """Rate-limit monitor preconfigured for Codex/Work usage windows."""

    def __init__(
        self,
        reader: RateLimitReader,
        sink: NotificationSink,
        *,
        state_path: Path,
        rate_limit_id: str = "codex",
        window_minutes: int = FIVE_HOUR_WINDOW_MINUTES,
        poll_seconds: float = 60.0,
        additional_window_minutes: tuple[int, ...] = (WEEKLY_WINDOW_MINUTES,),
        account_id: str | None = None,
        account_email: str | None = None,
    ) -> None:
        super().__init__(
            reader,
            sink,
            state_path=state_path,
            rate_limit_id=rate_limit_id,
            service_name="Codex/Work",
            notification_title="Codex-Nutzung",
            log_label="Codex",
            window_minutes=window_minutes,
            poll_seconds=poll_seconds,
            additional_window_minutes=additional_window_minutes,
            account_id=account_id,
            account_email=account_email,
            logger=LOGGER,
        )


class MultiAccountCodexRateLimitMonitor:
    """Poll the signed-in Codex account while keeping every account state isolated.

    Only the currently signed-in account is polled. Notification timers of the
    other saved accounts keep running from their stored reset timestamps.
    """

    def __init__(
        self,
        reader: AccountRateLimitReader,
        sink: NotificationSink,
        *,
        state_path: Path,
        rate_limit_id: str = "codex",
        poll_seconds: float = 60.0,
        profile_store: CodexAccountProfileStore | None = None,
    ) -> None:
        self._reader = reader
        self._sink = sink
        self._state_path = state_path
        self._rate_limit_id = rate_limit_id
        self._poll_seconds = poll_seconds
        self._profile_store = profile_store
        self._monitors: dict[str, CodexRateLimitMonitor] = {}

    def _ensure_saved_account_monitors(self) -> None:
        if self._profile_store is None:
            return
        for profile in self._profile_store.profiles():
            self._monitor_for(profile.account_id)

    async def run(self) -> None:
        LOGGER.info(
            "Mehrkonto-Codex-Nutzungsmonitor gestartet; Abfrage alle %g Sekunden.",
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
        delays = [
            delay
            for monitor in self._monitors.values()
            if (delay := monitor._seconds_until_any_scheduled_notification())
            is not None
        ]
        return min(delays) if delays else None

    def _next_confirmation_delay(self) -> float | None:
        delays = [
            delay
            for monitor in self._monitors.values()
            if (delay := monitor._seconds_until_any_confirmation_poll()) is not None
        ]
        return min(delays) if delays else None

    async def _send_due_notifications(self) -> bool:
        sent = False
        for monitor in self._monitors.values():
            sent = await monitor._send_due_scheduled_notifications() or sent
        return sent

    def _confirmation_poll_due(self) -> bool:
        return any(
            monitor._reset_confirmation_poll_due()
            for monitor in self._monitors.values()
        )

    def _mark_confirmation_polled(self) -> None:
        for monitor in self._monitors.values():
            monitor._mark_reset_confirmation_polled()

    async def check_once(self, *, report_limits: bool = False) -> bool:
        self._ensure_saved_account_monitors()
        notified_now = False
        for result in await self._reader.read_active_rate_limits():
            if report_limits:
                windows = extract_rate_limit_windows(
                    result.payload, limit_id=self._rate_limit_id
                )
                if windows:
                    LOGGER.info(
                        "Codex-Nutzungsstand beim Start für Konto %s:\n%s",
                        result.account_id,
                        "\n".join(format_window_status(window) for window in windows),
                    )
                else:
                    LOGGER.warning(
                        "Der App-Server lieferte für Konto %s keine lesbaren "
                        "Codex-Nutzungsfenster.",
                        result.account_id,
                    )
            monitor = self._monitor_for(result.account_id, result.account_email)
            notified_now = await monitor.observe(result.payload) or notified_now
        return notified_now

    def _monitor_for(
        self, account_id: str, account_email: str | None = None
    ) -> CodexRateLimitMonitor:
        monitor = self._monitors.get(account_id)
        if monitor is None:
            monitor = CodexRateLimitMonitor(
                self._reader,  # Used only by the wrapper's direct observe calls.
                self._sink,
                state_path=self._state_path,
                rate_limit_id=self._rate_limit_id,
                poll_seconds=self._poll_seconds,
                account_id=account_id,
                account_email=account_email,
            )
            self._monitors[account_id] = monitor
        else:
            monitor.set_account_email(account_email)
        return monitor

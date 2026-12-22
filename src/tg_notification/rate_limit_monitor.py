"""Shared rate-limit polling loop and single-account monitor."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from tg_api.errors import TelegramApiError

from .rate_limit_policy import (
    display_account_id,
    format_window_status,
    pre_reset_message,
    pre_reset_seconds,
    reset_detected,
    reset_message,
    reset_notification_is_timely,
    reset_relevant,
    scheduled_reset_message,
    weekly_capacity_exhausted,
    window_state_key,
)
from .rate_limit_state import RateLimitStateStore
from .rate_limits import (
    FIVE_HOUR_WINDOW_MINUTES,
    RateLimitReader,
    WEEKLY_WINDOW_MINUTES,
    extract_rate_limit_snapshot,
    extract_rate_limit_windows,
)
from .sinks import NotificationSink

LOGGER = logging.getLogger(__name__)
RESET_CONFIRMATION_DELAY_SECONDS = 15
NOTIFICATION_RETRY_SECONDS = 60.0
PRE_NOTIFICATION_REFRESH_COOLDOWN_SECONDS = 30.0

__all__ = [
    "NOTIFICATION_RETRY_SECONDS",
    "RateLimitMonitor",
    "RateLimitStateStore",
    "RESET_CONFIRMATION_DELAY_SECONDS",
    "format_window_status",
    "run_polling_loop",
]


async def run_polling_loop(
    *,
    poll_seconds: float,
    check_once: Callable[..., Awaitable[bool]],
    next_notification_delay: Callable[[], float | None],
    next_confirmation_delay: Callable[[], float | None],
    send_due_notifications: Callable[[], Awaitable[bool]],
    confirmation_poll_due: Callable[[], bool],
    mark_confirmation_polled: Callable[[], None],
) -> None:
    """Shared event loop for single- and multi-account rate-limit monitors."""
    await check_once(report_limits=True)
    loop = asyncio.get_running_loop()
    last_polled_at = loop.time()
    last_polled_wall_at = time.time()
    next_poll_at = last_polled_at + poll_seconds
    while True:
        delay_until_poll = max(0.0, next_poll_at - loop.time())
        delay_candidates = [delay_until_poll]
        notification_delay = next_notification_delay()
        if notification_delay is not None:
            delay_candidates.append(notification_delay)
        confirmation_delay = next_confirmation_delay()
        if confirmation_delay is not None:
            delay_candidates.append(confirmation_delay)
        await asyncio.sleep(min(delay_candidates))
        now_monotonic = loop.time()
        now_wall = time.time()
        due_delay = next_notification_delay()
        if due_delay is not None and due_delay <= 0.0 and (
            now_monotonic - last_polled_at >= PRE_NOTIFICATION_REFRESH_COOLDOWN_SECONDS
            or abs(now_wall - last_polled_wall_at)
            >= PRE_NOTIFICATION_REFRESH_COOLDOWN_SECONDS
        ):
            await check_once()
            last_polled_at = loop.time()
            last_polled_wall_at = time.time()
            next_poll_at = last_polled_at + poll_seconds
        await send_due_notifications()
        if confirmation_poll_due():
            mark_confirmation_polled()
            await check_once()
            last_polled_at = loop.time()
            last_polled_wall_at = time.time()
            next_poll_at = last_polled_at + poll_seconds
        elif loop.time() >= next_poll_at:
            await check_once()
            last_polled_at = loop.time()
            last_polled_wall_at = time.time()
            next_poll_at = last_polled_at + poll_seconds


class RateLimitMonitor:
    """Monitor 5-hour and weekly usage windows for a single service or account."""

    def __init__(
        self,
        reader: RateLimitReader,
        sink: NotificationSink,
        *,
        state_path: Path,
        rate_limit_id: str,
        service_name: str,
        notification_title: str,
        log_label: str,
        window_minutes: int = FIVE_HOUR_WINDOW_MINUTES,
        poll_seconds: float = 60.0,
        additional_window_minutes: tuple[int, ...] = (WEEKLY_WINDOW_MINUTES,),
        account_id: str | None = None,
        account_email: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._reader = reader
        self._sink = sink
        self._state = RateLimitStateStore(
            state_path,
            window_key=window_state_key(window_minutes),
            account_id=account_id,
        )
        self._account_id = account_id
        self._account_email = account_email or self._state.account_email()
        self._rate_limit_id = rate_limit_id
        self._window_minutes = window_minutes
        self._poll_seconds = poll_seconds
        self._service_name = service_name
        self._notification_title = notification_title
        self._log_label = log_label
        self._logger = logger or LOGGER
        self._next_send_retry_at = 0.0
        self._additional_monitors = tuple(
            RateLimitMonitor(
                reader,
                sink,
                state_path=state_path,
                rate_limit_id=rate_limit_id,
                service_name=service_name,
                notification_title=notification_title,
                log_label=log_label,
                window_minutes=additional_window,
                poll_seconds=poll_seconds,
                additional_window_minutes=(),
                account_id=account_id,
                account_email=self._account_email,
                logger=self._logger,
            )
            for additional_window in additional_window_minutes
            if additional_window != window_minutes
        )

    async def _safe_send_text(self, text: str) -> bool:
        try:
            await self._sink.send_text(text)
        except TelegramApiError as exc:
            self._next_send_retry_at = time.time() + NOTIFICATION_RETRY_SECONDS
            self._logger.warning(
                "Telegram notification for %s failed (retry in %g s): %s",
                self._log_label,
                NOTIFICATION_RETRY_SECONDS,
                exc,
            )
            return False
        self._next_send_retry_at = 0.0
        return True

    async def run(self) -> None:
        self._logger.info(
            "%s usage monitor started; polling every %g seconds.",
            self._log_label,
            self._poll_seconds,
        )
        await run_polling_loop(
            poll_seconds=self._poll_seconds,
            check_once=self.check_once,
            next_notification_delay=self._seconds_until_any_scheduled_notification,
            next_confirmation_delay=self._seconds_until_any_confirmation_poll,
            send_due_notifications=self._send_due_scheduled_notifications,
            confirmation_poll_due=self._reset_confirmation_poll_due,
            mark_confirmation_polled=self._mark_reset_confirmation_polled,
        )

    async def check_once(self, *, report_limits: bool = False) -> bool:
        payload = await self._reader.read_rate_limits()
        if report_limits:
            windows = extract_rate_limit_windows(payload, limit_id=self._rate_limit_id)
            if windows:
                self._logger.info(
                    f"Initial {self._log_label} usage status:\n%s",
                    "\n".join(format_window_status(window) for window in windows),
                )
            else:
                self._logger.warning(
                    "No readable %s usage windows returned at startup.",
                    self._log_label,
                )
        return await self.observe(payload)

    async def observe(self, payload: object) -> bool:
        notified_now = await self._observe_window(payload)
        for monitor in self._additional_monitors:
            notified_now = await monitor.observe(payload) or notified_now
        return notified_now

    async def _observe_window(self, payload: object) -> bool:
        snapshot = extract_rate_limit_snapshot(
            payload,
            limit_id=self._rate_limit_id,
            window_minutes=self._window_minutes,
        )
        if snapshot is None:
            self._logger.debug(
                "No matching %s rate limit found for %s-minute window.",
                self._log_label,
                self._window_minutes,
            )
            return False

        (
            previous,
            last_reset_notified,
            last_pre_reset_notified,
            last_reset_confirmation_polled,
        ) = self._state.load()
        notified_now = False
        if (
            reset_detected(previous, snapshot)
            and previous is not None
            and previous.resets_at != last_reset_notified
            and reset_notification_is_timely(previous, time.time())
            and not self._five_hour_reset_suppressed_by_weekly(payload)
        ):
            if await self._safe_send_text(
                self._notification_prefix()
                + reset_message(
                    snapshot,
                    service_name=self._service_name,
                    fallback_label=self._log_label,
                    logger=self._logger,
                )
            ):
                last_reset_notified = previous.resets_at
                notified_now = True
        self._state.save(
            snapshot,
            last_reset_notified_at=last_reset_notified,
            last_pre_reset_notified_at=last_pre_reset_notified,
            last_reset_confirmation_polled_at=last_reset_confirmation_polled,
            last_polled_at=int(time.time()),
            account_email=self._account_email,
        )
        return notified_now

    def _seconds_until_any_scheduled_notification(self) -> float | None:
        delays = [self._seconds_until_scheduled_notification()]
        delays.extend(
            monitor._seconds_until_scheduled_notification()
            for monitor in self._additional_monitors
        )
        available_delays = [delay for delay in delays if delay is not None]
        return min(available_delays) if available_delays else None

    def _seconds_until_any_confirmation_poll(self) -> float | None:
        delays = [self._seconds_until_confirmation_poll()]
        delays.extend(
            monitor._seconds_until_confirmation_poll()
            for monitor in self._additional_monitors
        )
        available_delays = [delay for delay in delays if delay is not None]
        return min(available_delays) if available_delays else None

    def _weekly_monitor(self) -> "RateLimitMonitor | None":
        if self._window_minutes == WEEKLY_WINDOW_MINUTES:
            return self
        for monitor in self._additional_monitors:
            if monitor._window_minutes == WEEKLY_WINDOW_MINUTES:
                return monitor
        return None

    def _five_hour_reset_suppressed(self) -> bool:
        """Suppress 5h reset notifications while the weekly quota is used up."""
        if self._window_minutes != FIVE_HOUR_WINDOW_MINUTES:
            return False
        weekly_monitor = self._weekly_monitor()
        if weekly_monitor is None:
            return False
        weekly_snapshot, *_ = weekly_monitor._state.load()
        return weekly_capacity_exhausted(weekly_snapshot)

    def _five_hour_reset_suppressed_by_weekly(self, payload: object) -> bool:
        """Same as `_five_hour_reset_suppressed`, using a freshly read payload.

        Used within a single `observe()` call, where the sibling weekly
        monitor's stored state may not have been refreshed yet. Falls back to
        stored weekly state if the payload omits the weekly window.
        """
        if self._window_minutes != FIVE_HOUR_WINDOW_MINUTES:
            return False
        weekly_snapshot = extract_rate_limit_snapshot(
            payload, limit_id=self._rate_limit_id, window_minutes=WEEKLY_WINDOW_MINUTES
        )
        if weekly_snapshot is not None:
            return weekly_capacity_exhausted(weekly_snapshot)
        return self._five_hour_reset_suppressed()

    def _seconds_until_scheduled_notification(self) -> float | None:
        snapshot, last_reset_notified, last_pre_reset_notified, _ = self._state.load()
        if (
            snapshot is None
            or snapshot.resets_at is None
            or not reset_relevant(snapshot)
            or self._five_hour_reset_suppressed()
        ):
            return None
        now = time.time()
        if not reset_notification_is_timely(snapshot, now):
            return None
        retry_delay = max(0.0, self._next_send_retry_at - now)
        pre_reset_at = snapshot.resets_at - pre_reset_seconds(snapshot)
        if (
            last_pre_reset_notified != snapshot.resets_at
            and pre_reset_at <= now < snapshot.resets_at
        ):
            return retry_delay
        if last_reset_notified != snapshot.resets_at and now >= snapshot.resets_at:
            return retry_delay
        candidates: list[float] = []
        if (
            last_pre_reset_notified != snapshot.resets_at
            and pre_reset_at > now
        ):
            candidates.append(pre_reset_at - now)
        if last_reset_notified != snapshot.resets_at and snapshot.resets_at > now:
            candidates.append(snapshot.resets_at - now)
        if candidates:
            return max(retry_delay, min(candidates))
        if (
            last_reset_notified != snapshot.resets_at
            or (
                last_pre_reset_notified != snapshot.resets_at
                and now < snapshot.resets_at
            )
        ):
            return retry_delay
        return None

    async def _send_due_scheduled_notifications(self) -> bool:
        sent = await self._send_due_window_notifications()
        for monitor in self._additional_monitors:
            sent = await monitor._send_due_window_notifications() or sent
        return sent

    async def _send_due_window_notifications(self) -> bool:
        (
            snapshot,
            last_reset_notified,
            last_pre_reset_notified,
            last_reset_confirmation_polled,
        ) = self._state.load()
        if (
            snapshot is None
            or snapshot.resets_at is None
            or not reset_relevant(snapshot)
            or self._five_hour_reset_suppressed()
        ):
            return False
        now = time.time()
        if not reset_notification_is_timely(snapshot, now):
            return False
        if now < self._next_send_retry_at:
            return False
        if (
            last_pre_reset_notified != snapshot.resets_at
            and snapshot.resets_at - pre_reset_seconds(snapshot)
            <= now
            < snapshot.resets_at
        ):
            if not await self._safe_send_text(
                self._notification_prefix()
                + pre_reset_message(
                    snapshot,
                    now=now,
                    service_name=self._service_name,
                    fallback_label=self._log_label,
                )
            ):
                return False
            self._state.save(
                snapshot,
                last_reset_notified_at=last_reset_notified,
                last_pre_reset_notified_at=snapshot.resets_at,
                last_reset_confirmation_polled_at=last_reset_confirmation_polled,
            )
            return True
        if last_reset_notified != snapshot.resets_at and now >= snapshot.resets_at:
            if not await self._safe_send_text(
                self._notification_prefix()
                + scheduled_reset_message(
                    snapshot,
                    service_name=self._service_name,
                    fallback_label=self._log_label,
                )
            ):
                return False
            self._state.save(
                snapshot,
                last_reset_notified_at=snapshot.resets_at,
                last_pre_reset_notified_at=last_pre_reset_notified,
                last_reset_confirmation_polled_at=last_reset_confirmation_polled,
            )
            return True
        return False

    def _seconds_until_confirmation_poll(self) -> float | None:
        snapshot, last_reset_notified, _, last_confirmation_polled = self._state.load()
        if (
            snapshot is None
            or snapshot.resets_at is None
            or not reset_relevant(snapshot)
            or self._five_hour_reset_suppressed()
            or last_reset_notified != snapshot.resets_at
            or last_confirmation_polled == snapshot.resets_at
        ):
            return None
        return max(
            0.0, snapshot.resets_at + RESET_CONFIRMATION_DELAY_SECONDS - time.time()
        )

    def _reset_confirmation_poll_due(self) -> bool:
        return any(
            monitor._seconds_until_confirmation_poll() == 0.0
            for monitor in (self, *self._additional_monitors)
        )

    def _mark_reset_confirmation_polled(self) -> None:
        for monitor in (self, *self._additional_monitors):
            if monitor._seconds_until_confirmation_poll() == 0.0:
                monitor._mark_window_reset_confirmation_polled()

    def _mark_window_reset_confirmation_polled(self) -> None:
        (
            snapshot,
            last_reset_notified,
            last_pre_reset_notified,
            _,
        ) = self._state.load()
        if snapshot is None or snapshot.resets_at is None:
            return
        self._state.save(
            snapshot,
            last_reset_notified_at=last_reset_notified,
            last_pre_reset_notified_at=last_pre_reset_notified,
            last_reset_confirmation_polled_at=snapshot.resets_at,
        )

    def _notification_prefix(self) -> str:
        if self._account_id is None:
            return f"{self._notification_title}\n\n"
        if self._account_email is not None:
            return f"{self._notification_title} – Account {self._account_email}\n\n"
        return (
            f"{self._notification_title} – Account "
            f"{display_account_id(self._account_id)}\n\n"
        )

    def set_account_email(self, account_email: str | None) -> None:
        if account_email is None:
            return
        self._account_email = account_email
        for monitor in self._additional_monitors:
            monitor.set_account_email(account_email)

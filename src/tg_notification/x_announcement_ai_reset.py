"""Monitor X accounts for Codex, ChatGPT, Antigravity, and Gemini reset announcements."""

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tg_api.errors import TelegramApiError

from .errors import XFeedError
from .json_state import (
    format_state_timestamp,
    load_json_dict,
    parse_state_timestamp,
    save_json_dict,
)
from .sinks import NotificationSink
from .x_posts import (
    DEFAULT_X_ANNOUNCEMENT_AI_RESET_ACCOUNTS,
    XPost,
    XTimelineReader,
    detect_products,
    is_reset_announcement,
    normalize_x_handle,
    post_sort_key,
)

LOGGER = logging.getLogger(__name__)

MAX_SEEN_IDS_PER_ACCOUNT = 200
MAX_EXCERPT_LENGTH = 500
DEFAULT_REQUEST_SPACING_SECONDS = 1.5
DEFAULT_RETRY_DELAY_SECONDS = 5.0
CONSECUTIVE_ERROR_ALERT_THRESHOLD = 4
NON_RETRYABLE_STATUS_CODES = frozenset({400, 401, 403, 404, 410, 429})

CONSECUTIVE_ERRORS_KEY = "consecutive_errors"
ERROR_ALERT_NOTIFIED_KEY = "error_alert_notified_at"
LAST_ERROR_KEY = "last_error"
LAST_ERROR_AT_KEY = "last_error_at"
RETRY_NOT_BEFORE_KEY = "retry_not_before"
SEEN_IDS_KEY = "seen_ids"
LAST_SEEN_ID_KEY = "last_seen_id"
INITIALIZED_AT_KEY = "initialized_at"
LAST_POLLED_AT_KEY = "last_polled_at"


def _format_published_at(post: XPost) -> str | None:
    if post.published_at is None:
        return None
    return post.published_at.astimezone().strftime("%Y-%m-%d %H:%M")


def _truncate_excerpt(raw: str) -> str:
    excerpt = raw.strip()
    if len(excerpt) > MAX_EXCERPT_LENGTH:
        return excerpt[: MAX_EXCERPT_LENGTH - 1].rstrip() + "…"
    return excerpt


def format_reset_notification(post: XPost) -> str:
    """Format a matching X post as a concise Telegram notification."""
    products = detect_products(post)
    header = (
        f"X Reset Announcement ({' / '.join(products)})"
        if products
        else "X Reset Announcement"
    )
    excerpt = _truncate_excerpt(post.text)

    lines = [
        header,
        "",
        f"@{post.handle} announced a reset:",
    ]
    if excerpt:
        lines.append(f'"{excerpt}"')
    if post.quoted_text:
        quoted_excerpt = _truncate_excerpt(post.quoted_text)
        if quoted_excerpt:
            quoted_label = (
                f"Quoted @{post.quoted_handle}:"
                if post.quoted_handle
                else "Quoted post:"
            )
            lines.extend(["", quoted_label, f'"{quoted_excerpt}"'])
    lines.append("")
    published = _format_published_at(post)
    if published:
        lines.append(f"Published: {published}")
    lines.append(post.url)
    return "\n".join(lines)


def _persistent_error_message(error_count: int, detail: str) -> str:
    return (
        "x-announcement-ai-reset\n\n"
        f"Fetching X channels failed {error_count} consecutive times for all "
        f"configured accounts.\nLast error: {detail}"
    )


def _consecutive_errors(payload: dict[str, Any]) -> int:
    raw = payload.get(CONSECUTIVE_ERRORS_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return max(0, raw)


def _record_error(target: dict[str, Any], detail: str, now_ts: float) -> int:
    count = _consecutive_errors(target) + 1
    target[CONSECUTIVE_ERRORS_KEY] = count
    target[LAST_ERROR_KEY] = detail
    target[LAST_ERROR_AT_KEY] = format_state_timestamp(now_ts)
    return count


def _clear_error(target: dict[str, Any], *, include_alert: bool = False) -> None:
    keys = [CONSECUTIVE_ERRORS_KEY, LAST_ERROR_KEY, LAST_ERROR_AT_KEY]
    if include_alert:
        keys.append(ERROR_ALERT_NOTIFIED_KEY)
    for key in keys:
        target.pop(key, None)


def _numeric_id(value: object) -> int | None:
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


@dataclass(slots=True)
class _AccountCursor:
    """Bounded per-account deduplication window and highest numeric watermark."""

    seen_ids: list[str]
    seen_set: set[str]
    last_seen_id: str | None

    @classmethod
    def from_entry(cls, entry: dict[str, Any]) -> "_AccountCursor":
        raw_ids = entry.get(SEEN_IDS_KEY)
        seen_ids = (
            [item for item in raw_ids if isinstance(item, str) and item]
            if isinstance(raw_ids, list)
            else []
        )
        raw_last = entry.get(LAST_SEEN_ID_KEY)
        last_seen_id = raw_last if isinstance(raw_last, str) else None
        return cls(seen_ids=seen_ids, seen_set=set(seen_ids), last_seen_id=last_seen_id)

    def has_seen(self, post_id: str) -> bool:
        if post_id in self.seen_set:
            return True
        post_num = _numeric_id(post_id)
        last_num = _numeric_id(self.last_seen_id)
        return post_num is not None and last_num is not None and post_num <= last_num

    def record(self, post_id: str) -> None:
        if post_id not in self.seen_set:
            self.seen_ids.append(post_id)
            self.seen_set.add(post_id)
        if len(self.seen_ids) > MAX_SEEN_IDS_PER_ACCOUNT:
            numeric_entries = [
                (int(item), item) for item in self.seen_ids if item.isdigit()
            ]
            if len(numeric_entries) == len(self.seen_ids):
                numeric_entries.sort(key=lambda pair: pair[0])
                self.seen_ids = [
                    pair[1] for pair in numeric_entries[-MAX_SEEN_IDS_PER_ACCOUNT:]
                ]
            else:
                self.seen_ids = self.seen_ids[-MAX_SEEN_IDS_PER_ACCOUNT:]
            self.seen_set = set(self.seen_ids)

        post_num = _numeric_id(post_id)
        last_num = _numeric_id(self.last_seen_id)
        if post_num is not None and (last_num is None or post_num > last_num):
            self.last_seen_id = post_id
        elif self.last_seen_id is None:
            self.last_seen_id = post_id

    def apply_to(self, entry: dict[str, Any]) -> None:
        entry[SEEN_IDS_KEY] = self.seen_ids
        if self.last_seen_id is not None:
            entry[LAST_SEEN_ID_KEY] = self.last_seen_id


def _is_retryable_error(error: XFeedError) -> bool:
    if error.status_code is None:
        return True
    if error.status_code in NON_RETRYABLE_STATUS_CODES:
        return False
    return error.status_code >= 500


async def _safe_send(sink: NotificationSink, text: str, *, context: str) -> bool:
    try:
        await sink.send_text(text)
    except TelegramApiError as exc:
        LOGGER.warning("Telegram notification for %s failed: %s", context, exc)
        return False
    return True


class XAnnouncementAiResetMonitor:
    """Run a single check across configured X handles for reset announcements."""

    def __init__(
        self,
        reader: XTimelineReader,
        sink: NotificationSink,
        *,
        state_path: Path,
        handles: tuple[str, ...] = DEFAULT_X_ANNOUNCEMENT_AI_RESET_ACCOUNTS,
        error_alert_threshold: int = CONSECUTIVE_ERROR_ALERT_THRESHOLD,
        request_spacing_seconds: float = DEFAULT_REQUEST_SPACING_SECONDS,
        retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
    ) -> None:
        self._reader = reader
        self._sink = sink
        self._state_path = state_path
        self._handles = tuple(normalize_x_handle(handle) for handle in handles)
        self._error_alert_threshold = max(1, error_alert_threshold)
        self._request_spacing_seconds = max(0.0, request_spacing_seconds)
        self._retry_delay_seconds = max(0.0, retry_delay_seconds)

    def _load_state(self) -> dict[str, Any]:
        payload = load_json_dict(self._state_path)
        if not isinstance(payload.get("accounts"), dict):
            payload["accounts"] = {}
        return payload

    def _save_state(self, payload: dict[str, Any]) -> None:
        save_json_dict(self._state_path, payload)

    async def _process_account_posts(
        self,
        handle: str,
        entry: dict[str, Any],
        posts: tuple[XPost, ...],
        *,
        now_ts: float,
    ) -> bool:
        ordered = sorted(posts, key=post_sort_key)
        cursor = _AccountCursor.from_entry(entry)

        if entry.get(INITIALIZED_AT_KEY) is None:
            for post in ordered:
                cursor.record(post.id)
            entry[INITIALIZED_AT_KEY] = format_state_timestamp(now_ts)
            cursor.apply_to(entry)
            LOGGER.info(
                "Initialized x-announcement-ai-reset for @%s (%d existing posts as baseline).",
                handle,
                len(ordered),
            )
            return False

        sent_any = False
        for post in ordered:
            if cursor.has_seen(post.id):
                continue
            if is_reset_announcement(post, monitored_handles=self._handles):
                message = format_reset_notification(post)
                if not await _safe_send(self._sink, message, context=f"X @{handle}"):
                    # Stop advancing cursor so the unsent alert is retried next poll.
                    break
                sent_any = True
                LOGGER.info(
                    "Sent X reset notification for @%s (%s).",
                    handle,
                    post.id,
                )
            cursor.record(post.id)

        cursor.apply_to(entry)
        return sent_any

    async def _fetch_with_retry(self, handle: str) -> tuple[XPost, ...]:
        try:
            return await self._reader.fetch_posts(handle)
        except XFeedError as exc:
            if not _is_retryable_error(exc):
                raise
            LOGGER.warning(
                "X fetch for @%s failed (%s); retrying once in %g seconds.",
                handle,
                exc,
                self._retry_delay_seconds,
            )
            if self._retry_delay_seconds > 0:
                await asyncio.sleep(self._retry_delay_seconds)
            return await self._reader.fetch_posts(handle)

    async def _check_handle(
        self,
        handle: str,
        accounts: dict[str, Any],
        *,
        now_ts: float,
    ) -> tuple[bool, bool, XFeedError | None]:
        """Return ``(succeeded, sent_notification, error)`` for one handle."""
        account_key = handle.lower()
        existing = accounts.get(account_key)
        entry: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        entry["handle"] = handle

        try:
            posts = await self._fetch_with_retry(handle)
        except XFeedError as exc:
            LOGGER.warning("X fetch for @%s failed: %s", handle, exc)
            _record_error(entry, str(exc), now_ts)
            accounts[account_key] = entry
            return False, False, exc

        _clear_error(entry)
        entry[LAST_POLLED_AT_KEY] = format_state_timestamp(now_ts)
        sent_any = await self._process_account_posts(handle, entry, posts, now_ts=now_ts)
        accounts[account_key] = entry
        return True, sent_any, None

    async def _update_global_error_state(
        self,
        payload: dict[str, Any],
        *,
        any_succeeded: bool,
        last_error: XFeedError | None,
        now_ts: float,
    ) -> bool:
        if any_succeeded:
            if (
                payload.get(ERROR_ALERT_NOTIFIED_KEY) is not None
                or _consecutive_errors(payload) > 0
            ):
                LOGGER.info("x-announcement-ai-reset polling recovered successfully.")
                _clear_error(payload, include_alert=True)
            return False

        if last_error is None:
            payload[CONSECUTIVE_ERRORS_KEY] = _consecutive_errors(payload) + 1
            return False

        count = _record_error(payload, str(last_error), now_ts)
        if (
            count >= self._error_alert_threshold
            and payload.get(ERROR_ALERT_NOTIFIED_KEY) is None
            and await _safe_send(
                self._sink,
                _persistent_error_message(count, str(last_error)),
                context="x-announcement-ai-reset",
            )
        ):
            payload[ERROR_ALERT_NOTIFIED_KEY] = format_state_timestamp(now_ts)
            return True
        return False

    async def check_once(self) -> bool:
        """Poll every configured X account once and return True if any alert was sent."""
        if not self._handles:
            return False

        payload = self._load_state()
        now_ts = time.time()
        retry_not_before = parse_state_timestamp(payload.get(RETRY_NOT_BEFORE_KEY))
        if retry_not_before is not None and now_ts < retry_not_before:
            LOGGER.info(
                "x-announcement-ai-reset paused due to rate limit until %s.",
                format_state_timestamp(retry_not_before),
            )
            return False
        payload.pop(RETRY_NOT_BEFORE_KEY, None)

        accounts: dict[str, Any] = payload["accounts"]
        any_succeeded = False
        sent_any = False
        last_error: XFeedError | None = None

        for index, handle in enumerate(self._handles):
            if index > 0 and self._request_spacing_seconds > 0:
                await asyncio.sleep(self._request_spacing_seconds)
            succeeded, sent_handle, error = await self._check_handle(
                handle, accounts, now_ts=now_ts
            )
            any_succeeded = any_succeeded or succeeded
            sent_any = sent_any or sent_handle
            if error is not None:
                last_error = error
                if error.status_code == 429:
                    if error.retry_after_seconds is not None:
                        payload[RETRY_NOT_BEFORE_KEY] = format_state_timestamp(
                            now_ts + error.retry_after_seconds
                        )
                    LOGGER.warning(
                        "Received HTTP 429 for @%s; skipping remaining channels in "
                        "this cycle.",
                        handle,
                    )
                    break

        alert_sent = await self._update_global_error_state(
            payload,
            any_succeeded=any_succeeded,
            last_error=last_error,
            now_ts=now_ts,
        )
        self._save_state(payload)
        return sent_any or alert_sent

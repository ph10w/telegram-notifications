"""JSON persistence for per-window and per-account rate-limit state."""

from dataclasses import asdict
from pathlib import Path
from typing import Any

from .json_state import (
    format_state_timestamp,
    load_json_dict,
    parse_state_timestamp,
    save_json_dict,
)
from .rate_limits import RateLimitSnapshot


class RateLimitStateStore:
    def __init__(
        self, path: Path, *, window_key: str, account_id: str | None = None
    ) -> None:
        self._path = path
        self._window_key = window_key
        self._account_id = account_id

    def load_document(self) -> dict[str, Any]:
        return load_json_dict(self._path)

    def save_document(self, payload: dict[str, Any]) -> None:
        save_json_dict(self._path, payload)

    def load(
        self,
    ) -> tuple[RateLimitSnapshot | None, int | None, int | None, int | None]:
        payload = self.load_document()
        if not payload:
            return None, None, None, None
        if self._account_id is not None:
            accounts = payload.get("accounts")
            if not isinstance(accounts, dict):
                return None, None, None, None
            payload = accounts.get(self._account_id)
            if not isinstance(payload, dict):
                return None, None, None, None
        windows = payload.get("windows")
        if not isinstance(windows, dict):
            return None, None, None, None
        payload = windows.get(self._window_key)
        if not isinstance(payload, dict):
            return None, None, None, None
        try:
            snapshot = RateLimitSnapshot(
                limit_id=str(payload["limit_id"]),
                used_percent=float(payload["used_percent"]),
                window_duration_minutes=int(payload["window_duration_minutes"]),
                resets_at=(
                    parse_state_timestamp(payload["resets_at"])
                    if payload.get("resets_at") is not None
                    else None
                ),
            )
        except (KeyError, TypeError, ValueError):
            return None, None, None, None
        reset_notified = payload.get(
            "last_reset_notified_at", payload.get("last_notified_resets_at")
        )
        pre_reset_notified = payload.get("last_pre_reset_notified_at")
        confirmation_polled = payload.get("last_reset_confirmation_polled_at")
        return (
            snapshot,
            parse_state_timestamp(reset_notified),
            parse_state_timestamp(pre_reset_notified),
            parse_state_timestamp(confirmation_polled),
        )

    def save(
        self,
        snapshot: RateLimitSnapshot,
        *,
        last_reset_notified_at: int | None,
        last_pre_reset_notified_at: int | None,
        last_reset_confirmation_polled_at: int | None,
        last_polled_at: int | None = None,
        account_email: str | None = None,
    ) -> None:
        window_payload: dict[str, Any] = {
            **asdict(snapshot),
            "resets_at": format_state_timestamp(snapshot.resets_at),
            "last_reset_notified_at": format_state_timestamp(last_reset_notified_at),
            "last_pre_reset_notified_at": format_state_timestamp(
                last_pre_reset_notified_at
            ),
            "last_reset_confirmation_polled_at": format_state_timestamp(
                last_reset_confirmation_polled_at
            ),
        }
        payload = self.load_document()
        if self._account_id is None:
            if last_polled_at is not None:
                payload["last_polled_at"] = format_state_timestamp(last_polled_at)
            windows = payload.get("windows")
            if not isinstance(windows, dict):
                windows = {}
            windows[self._window_key] = window_payload
            payload["windows"] = windows
        else:
            accounts = payload.get("accounts")
            if not isinstance(accounts, dict):
                accounts = {}
            account_payload = accounts.get(self._account_id)
            if not isinstance(account_payload, dict):
                account_payload = {}
            if last_polled_at is not None:
                account_payload["last_polled_at"] = format_state_timestamp(
                    last_polled_at
                )
            if account_email is not None:
                account_payload["email"] = account_email
            windows = account_payload.get("windows")
            if not isinstance(windows, dict):
                windows = {}
            windows[self._window_key] = window_payload
            account_payload["windows"] = windows
            accounts[self._account_id] = account_payload
            payload["accounts"] = accounts
        self.save_document(payload)

    def account_email(self) -> str | None:
        if self._account_id is None:
            return None
        try:
            email = self.load_document()["accounts"][self._account_id].get("email")
        except (KeyError, TypeError):
            return None
        return email.strip() if isinstance(email, str) and email.strip() else None

"""Shared test doubles for tg_notification monitor tests."""

from tg_api.errors import TelegramApiError


class RecordingSink:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send_text(self, text: str) -> None:
        self.messages.append(text)


class FlakySink:
    def __init__(self, *, fail_count: int = 1, message: str = "network down") -> None:
        self._fail_count = fail_count
        self._message = message
        self.calls = 0

    async def send_text(self, text: str) -> None:
        self.calls += 1
        if self.calls <= self._fail_count:
            raise TelegramApiError(self._message)

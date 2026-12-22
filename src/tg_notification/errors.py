class NotificationConfigError(ValueError):
    """Notification configuration is missing or invalid."""


class TelegramNotificationError(RuntimeError):
    """A Telegram Bot API operation failed."""


class CodexAppServerError(RuntimeError):
    """The Codex app-server could not be started or queried."""


class GeminiUsageError(RuntimeError):
    """The local Antigravity/Gemini CLI could not be queried for usage."""


class GeminiAuthRequiredError(GeminiUsageError):
    """The local Antigravity/Gemini CLI requires interactive authentication."""


class XFeedError(RuntimeError):
    """An X timeline or feed could not be fetched or parsed."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds

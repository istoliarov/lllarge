"""Normalized error taxonomy and localized error messages."""

from __future__ import annotations

from dataclasses import dataclass

from lllarge.i18n import tr


class LLLargeError(Exception):
    """Base error for lllarge."""

    upload_uncertain: bool = False
    error_class: str = "permanent"
    message_key: str = "msg.file_failed"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        http_status: int | None = None,
        user_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code or self.__class__.__name__
        self.http_status = http_status
        self.user_message = user_message or tr(self.message_key)


class TransientNetworkError(LLLargeError):
    """Temporary network/server failure — safe to auto-retry with backoff."""

    error_class = "transient_network"
    retry_after: float | None = None
    registration_check_available: bool = False
    message_key = "msg.network_error"


class ServiceUnavailableError(TransientNetworkError):
    """HTTP 503 applies to upcoming requests, even for different files."""

    message_key = "msg.unavailable"

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message, http_status=503)
        self.retry_after = retry_after


class RequestDeferred(ServiceUnavailableError):
    """Locally deferred request. No new server failure or retry was consumed."""

    registration_saved: bool = False


class RateLimitError(TransientNetworkError):
    """Apple rate-limiting (HTTP 421 / 429) with optional Retry-After."""

    error_class = "rate_limit"
    message_key = "msg.throttled"

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        http_status: int | None = 429,
        code: str = "RateLimitError",
    ) -> None:
        super().__init__(message, code=code, http_status=http_status)
        self.retry_after = retry_after


class AuthExpiredError(LLLargeError):
    """Apple ID session / trust token / PCS cookie expired — pause queue for 2FA."""

    error_class = "auth_expired"
    message_key = "msg.session_ended"


class PermanentAssetError(LLLargeError):
    """Fatal error for a single file — quarantine item, continue rest of queue."""

    error_class = "permanent"
    message_key = "msg.rejected"


class ConfirmationTimeout(PermanentAssetError):
    """The receipt did not become verifiable before its polling deadline."""

    upload_uncertain = True
    message_key = "msg.confirmation_timeout"


class StorageQuotaError(LLLargeError):
    """Not enough free space in iCloud or target local disk."""

    error_class = "quota"
    message_key = "msg.no_space"


@dataclass(slots=True)
class FormattedError:
    error_class: str
    code: str
    user_message: str
    technical_detail: str
    http_status: int | None = None


def format_error(exc: Exception) -> FormattedError:
    """Convert any exception into a user-friendly Russian summary + technical detail."""
    if isinstance(exc, LLLargeError):
        parts = [exc.code]
        if exc.http_status is not None:
            parts.append(f"HTTP {exc.http_status}")
        if str(exc):
            parts.append(str(exc))
        return FormattedError(
            error_class=exc.error_class,
            code=exc.code,
            user_message=exc.user_message,
            technical_detail=" · ".join(parts),
            http_status=exc.http_status,
        )

    if isinstance(exc, FileNotFoundError):
        return FormattedError(
            error_class="permanent",
            code="FileNotFoundError",
            user_message=tr("msg.missing_source"),
            technical_detail=f"FileNotFoundError · {exc}",
        )

    if isinstance(exc, PermissionError):
        return FormattedError(
            error_class="permanent",
            code="PermissionError",
            user_message=tr("msg.permission_denied"),
            technical_detail=f"PermissionError · {exc}",
        )

    return FormattedError(
        error_class="permanent",
        code=type(exc).__name__,
        user_message=tr("msg.unexpected_error"),
        technical_detail=f"{type(exc).__name__} · {exc}",
    )

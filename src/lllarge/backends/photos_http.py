"""HTTP validation shared by the authentication and Photos transports."""

from __future__ import annotations

import math
import time
from contextlib import nullcontext
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import requests

from lllarge.backends.request_pacer import RequestPacer
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    ServiceUnavailableError,
    TransientNetworkError,
)

_HOSTS = (
    "icloud.com",
    "icloud.com.cn",
    "icloud-content.com",
    "icloud-content.com.cn",
    "apple.com",
    "apple.com.cn",
)


def trusted_url(url: str) -> str:
    """Validate a single Apple endpoint before starting a request."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme == "https"
            and not parts.fragment
            and parts.username is None
            and parts.port in (None, 443)
            and parts.netloc.isascii()
            and not any(ch in url for ch in ("\\", "\n", "\t", "\r", " "))
            and any(host == domain or host.endswith("." + domain) for domain in _HOSTS)
        ):
            return url
    except (ValueError, TypeError, AttributeError):
        pass
    raise PermanentAssetError("Untrusted iCloud endpoint")


def get_original(
    session: requests.Session,
    url: str,
    *,
    offset: int = 0,
    end: int | None = None,
    pacer: RequestPacer | None = None,
    stage: str = "reconcile",
) -> requests.Response:
    """Follow at most five validated GET redirects without losing Range."""
    headers = {"Accept-Encoding": "identity"}
    if end is not None:
        headers["Range"] = f"bytes={offset}-{end}"
    elif offset:
        headers["Range"] = f"bytes={offset}-"
    visited: set[str] = set()
    for _ in range(6):
        url = trusted_url(url)
        if url in visited:
            break
        visited.add(url)
        with pacer.request(stage, media=True) if pacer else nullcontext() as outcome:
            response = session.get(
                url, stream=True, allow_redirects=False, headers=headers, timeout=(15, 60)
            )
            if outcome is not None:
                outcome.http_status = outcome.status = response.status_code
                if response.status_code in (421, 429, 503):
                    retry_after = response.headers.get("Retry-After")
                    outcome.header_after = parse_retry_after(retry_after)
                    outcome.retry_after = outcome.header_after or 0
        if response.status_code not in (301, 302, 303, 307, 308):
            return response
        location = response.headers.get("Location")
        response.close()
        if not location:
            break
        try:
            url = urljoin(url, location)
        except ValueError:
            raise PermanentAssetError("Invalid iCloud redirect") from None
    raise PermanentAssetError("Invalid iCloud redirect chain")


def parse_retry_after(header: str | None) -> float | None:
    if not header:
        return None
    try:
        seconds = float(header)
    except (ValueError, TypeError):
        try:
            dt = parsedate_to_datetime(header)
            if dt.tzinfo is None:
                return None
            seconds = max(0.0, dt.timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def check_status(status: int, retry_after: float | None = None) -> None:
    if 200 <= status < 300:
        return
    detail = f"iCloud HTTP {status}"
    if status in (401, 403):
        raise AuthExpiredError(detail, http_status=status)
    if status in (421, 429):
        raise RateLimitError(detail, retry_after=retry_after or 30, http_status=status)
    if status == 503:
        raise ServiceUnavailableError(detail, retry_after=retry_after)
    if status >= 500 or status == 408:
        raise TransientNetworkError(detail, http_status=status)
    raise PermanentAssetError(detail, http_status=status)


CLOUD_STATUS = {
    "AUTHENTICATION_FAILED": 401,
    "ACCESS_DENIED": 403,
    "AUTHENTICATION_REQUIRED": 421,
    "THROTTLED": 429,
    "TRY_AGAIN_LATER": 503,
    "SERVICE_UNAVAILABLE": 503,
    "INTERNAL_ERROR": 500,
}


def check_cloud_error(record: dict) -> None:
    code = record.get("serverErrorCode")
    if code is None:
        return
    status = CLOUD_STATUS.get(code, 400) if isinstance(code, str) else 400
    check_status(status, parse_retry_after(str(record.get("retryAfter", ""))))

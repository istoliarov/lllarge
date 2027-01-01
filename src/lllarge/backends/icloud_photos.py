"""Real iCloud Photos backend with icloudpd authentication + streaming Range downloads."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, closing
from contextvars import ContextVar
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any

import requests
from pyicloud_ipd.exceptions import (
    PyiCloud2SARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudConnectionErrorException,
    PyiCloudConnectionException,
    PyiCloudException,
    PyiCloudFailedLoginException,
    PyiCloudFailedMFAException,
    PyiCloudServiceNotActivatedException,
    PyiCloudServiceUnavailableException,
)

from lllarge.backends.bandwidth import BandwidthLimiter
from lllarge.backends.base import (
    ConfirmationDeferred,
    ProgressCallback,
    RequestObserver,
    RequestOutcome,
    UploadReceipt,
    UploadResult,
    VideoVariant,
)
from lllarge.backends.confirmations import UploadConfirmations, unconfirmed
from lllarge.backends.ipd_auth import ChallengeExpiredError, IpdService
from lllarge.backends.media import MediaReader
from lllarge.backends.photos_api import PhotosAPI
from lllarge.backends.photos_http import check_status, get_original, parse_retry_after
from lllarge.backends.photos_library import PhotosLibrary
from lllarge.backends.reconciliation import UploadReconciliation
from lllarge.backends.request_pacer import RequestPacer
from lllarge.backends.smart_switch import UploadMetadata
from lllarge.backends.upload_stream import monitor_upload
from lllarge.errors import (
    AuthExpiredError,
    LLLargeError,
    PermanentAssetError,
    RateLimitError,
    RequestDeferred,
    ServiceUnavailableError,
    TransientNetworkError,
)
from lllarge.i18n import tr
from lllarge.models import AuthState, RemoteAsset, ServiceName, StorageQuota, TwoFactorDelivery
from lllarge.platform.paths import to_os_path

logger = logging.getLogger("lllarge.icloud")

DOWNLOAD_CHUNK_BYTES = 64 * 1024
ASSET_CACHE_LIMIT = 128
RESEND_INTERVAL = 30
_can_send: ContextVar[Callable[[], bool]] = ContextVar("can_send", default=lambda: True)
_reconciling = ContextVar("reconciling", default=False)


def _check_download_status(resp: requests.Response) -> None:
    status = resp.status_code
    if status in (401, 403):
        raise AuthExpiredError(tr("msg.download_expired"), http_status=status)
    if status in (421, 429):
        raise RateLimitError(
            tr("msg.download_limited"),
            retry_after=parse_retry_after(resp.headers.get("Retry-After")) or 30.0,
            http_status=status,
        )
    if status == 503:
        raise ServiceUnavailableError(
            "HTTP 503", retry_after=parse_retry_after(resp.headers.get("Retry-After"))
        )
    if status >= 500 or status == 408:
        raise TransientNetworkError(tr("msg.apple_server_error"), http_status=status)
    if status not in (200, 206):
        raise PermanentAssetError(tr("msg.download_failed"), http_status=status)


def _download_bounds(resp: requests.Response, offset: int, expected: int) -> tuple[int, int, int]:
    """Validate a response before writing. Bounds are [start, stop) in the original."""
    length = resp.headers.get("Content-Length")
    if length is not None and not re.fullmatch(r"[0-9]+", length):
        raise TransientNetworkError("Invalid Content-Length")
    content_range = resp.headers.get("Content-Range")
    if resp.status_code == 206 or content_range is not None:
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range or "")
        if not match:
            raise TransientNetworkError("Missing or invalid Content-Range")
        start, end, total = map(int, match.groups())
        stop = end + 1
        if (
            not start < stop <= total
            or (expected and total != expected)
            or (resp.status_code == 206 and start != offset)
            or (resp.status_code == 200 and (start != 0 or stop != total))
        ):
            raise TransientNetworkError("Unexpected Content-Range")
    else:
        start = 0
        stop = total = expected or int(length or 0)
    if not total:
        raise PermanentAssetError("Original file size unavailable")
    if length is not None and int(length) != stop - start:
        raise TransientNetworkError("Unexpected Content-Length")
    return start, stop, total


def _auth_error(message: str, status: int = 401) -> AuthExpiredError:
    return AuthExpiredError(message, user_message=message, http_status=status)


def _login_error(exc: Exception) -> LLLargeError:
    """Never expose account details, verification codes or Apple response bodies."""
    error = _classify_icloud_exception(exc)
    if isinstance(error, RateLimitError):
        error.user_message = tr("msg.apple_limited")
        return error
    if isinstance(error, (TransientNetworkError, AuthExpiredError)):
        return error
    return _auth_error(tr("msg.verification_failed"), 502)


def _classify_icloud_exception(exc: Exception) -> Exception:
    """Map errors without surfacing signed URLs or account-specific response text."""
    if isinstance(exc, LLLargeError):
        return exc
    detail = type(exc).__name__
    if isinstance(
        exc,
        (PyiCloud2SARequiredException, PyiCloudFailedLoginException, PyiCloudFailedMFAException),
    ):
        return AuthExpiredError(detail, http_status=401)
    if isinstance(exc, PyiCloudServiceNotActivatedException):
        return AuthExpiredError(detail, http_status=403)
    if isinstance(exc, PyiCloudServiceUnavailableException):
        return ServiceUnavailableError(detail)
    cause = exc.__cause__ or exc
    response = getattr(cause, "response", None)
    if response is not None and isinstance(response.status_code, int):
        try:
            delay = parse_retry_after(response.headers.get("Retry-After"))
            check_status(response.status_code, delay)
        except LLLargeError as error:
            return error
    if isinstance(exc, PyiCloudAPIResponseException):
        if str(exc.code).isdigit():
            try:
                check_status(int(exc.code))
            except LLLargeError as error:
                return error
        return TransientNetworkError(detail)
    if isinstance(
        exc,
        (
            PyiCloudConnectionException,
            PyiCloudConnectionErrorException,
            requests.RequestException,
            TimeoutError,
            ConnectionError,
        ),
    ):
        return TransientNetworkError(detail)
    if isinstance(exc, PyiCloudException):
        return PermanentAssetError(detail)
    return exc


class ICloudPhotosBackend:
    """
    Production iCloud Photos adapter:
      - Apple ID + 2FA via icloudpd (password is NEVER persisted on disk)
      - Remembered sessions in sessions_dir, single-use sessions in fresh private subdirectories
      - Real iCloud+ storage quota inspection
      - Streaming upload (zero temp disk copies)
      - Streaming Range-resumable download directly into target *.part file
    """

    service_name: ServiceName = "icloud_photos"
    smart_features = frozenset({"albums", "clips", "dates", "favorites", "live_pair"})

    def __init__(
        self,
        sessions_dir: Path,
        *,
        service_factory: Any = IpdService,
    ) -> None:
        self.sessions_dir = Path(sessions_dir)
        self.bandwidth = BandwidthLimiter()
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._meta_path = self.sessions_dir / "ipd_account_meta.json"
        self._service_factory = service_factory
        self._api: Any | None = None
        self._media: MediaReader | None = None
        self._pacer = RequestPacer(is_paused=lambda: not _can_send.get()())
        self._confirmations = UploadConfirmations()
        self._reconciliation = UploadReconciliation(
            lambda: self._api, self._photos, self._hash_stream
        )
        self._auth_lock = asyncio.Lock()
        self._remember = True
        self._temporary_session: TemporaryDirectory[str] | None = None
        self._delivery: TwoFactorDelivery | None = None
        self._next_request = 0.0
        self._account_hint: str | None = self._load_account_hint()
        self._asset_cache: OrderedDict[str, Any] = OrderedDict()
        self._album_positions: OrderedDict[str, int] = OrderedDict()
        self._album_lock = asyncio.Lock()
        self._cache_lock = Lock()

    def upload_pace_since(self) -> float:
        return self._pacer.upload_pace_since()

    def begin_upload_probe(self, since: float, *, third: bool = False) -> bool:
        return self._pacer.begin_upload_probe(since, third=third)

    def end_upload_probe(self) -> None:
        self._pacer.end_upload_probe()

    def record_confirmed_upload(self, size: int, started_at: float) -> None:
        self._pacer.confirmed(size, started_at)

    def configure_requests(
        self,
        remaining: Callable[[], float],
        observe: RequestObserver,
    ) -> None:
        self._pacer.remaining = remaining

        def on_stage(stage: str, elapsed: float, outcome: RequestOutcome, waited: float) -> None:
            if stage == "catalog" and _reconciling.get():
                stage = "reconcile"
            observe(stage, elapsed, outcome, waited)

        self._pacer.observe = on_stage

    def _photos(self, api: Any) -> Any:
        photos = api.photos
        if isinstance(photos, PhotosAPI):
            photos.pacer = self._pacer
        return photos

    def _load_account_hint(self) -> str | None:
        if not self._meta_path.exists():
            return None
        try:
            data = json.loads(self._meta_path.read_text(encoding="utf-8"))
            return data.get("apple_id")
        except Exception:
            return None

    def _save_account_hint(self, apple_id: str | None) -> None:
        self._account_hint = apple_id
        if apple_id is None:
            if self._meta_path.exists():
                self._meta_path.unlink(missing_ok=True)
            return
        self._meta_path.write_text(
            json.dumps({"apple_id": apple_id}, ensure_ascii=False),
            encoding="utf-8",
        )

    def _cached_service(self) -> Any:
        # A passive session lookup must not consult the OS keyring or send a login request.
        return self._service_factory(
            self._account_hint,
            password=None,
            cookie_directory=str(self.sessions_dir),
            authenticate=False,
            pause_2fa=True,
        )

    def _forget_saved_session(self) -> None:
        if not self._remember:
            return
        self._meta_path.unlink(missing_ok=True)
        if self._account_hint:
            # Let the adapter remove only the cookie jar and token for the previous account.
            api = self._api if self._api is not None else self._cached_service()
            clear = getattr(getattr(api, "session", None), "clear_persistence", None)
            if clear is not None:
                clear()

    def _try_restore_session_sync(self) -> None:
        if self._api is not None or not self._remember or not self._account_hint:
            return
        try:
            api = self._cached_service()
            if not api.session.data.get("session_token"):
                return
            api.authenticate(pause_2fa=True)
            # A paused token does not carry the live challenge from a previous process.
            # Status polling must never trigger a notification or show a stale code form.
            if api.requires_2fa or not api.is_trusted_session:
                return
            self._api = api
        except Exception as exc:
            logger.info("Cached iCloud session not active yet: %s", type(exc).__name__)
            self._api = None

    def _extract_quota_sync(self, api: Any) -> StorageQuota | None:
        try:
            usage = api.account.storage.usage
            return StorageQuota(
                total_bytes=int(usage.total_storage_in_bytes),
                used_bytes=int(usage.used_storage_in_bytes),
                available_bytes=int(usage.available_storage_in_bytes),
                over_quota=bool(usage.quota_over),
                almost_full=bool(usage.quota_almost_full),
            )
        except Exception as exc:
            logger.debug("Could not fetch iCloud storage quota: %s", type(exc).__name__)
            return None

    def _build_auth_state_sync(self, *, include_quota: bool = True) -> AuthState:
        self._try_restore_session_sync()
        if self._api is None:
            return AuthState(
                authenticated=False,
                remember=self._remember,
                requires_2fa=False,
                account_hint=self._account_hint,
                backend_name=self.service_name,
            )
        requires_2fa = bool(getattr(self._api, "requires_2fa", False))
        authenticated = not requires_2fa and self._api.is_trusted_session
        webservices = getattr(self._api, "webservices", {}) or {}
        web_ok = bool(webservices.get("ckdatabasews") or webservices.get("photos"))
        quota = self._extract_quota_sync(self._api) if authenticated and include_quota else None
        return AuthState(
            authenticated=authenticated,
            remember=self._remember,
            requires_2fa=requires_2fa,
            two_factor_delivery=self._delivery if requires_2fa else None,
            two_factor_retry_after=self._retry_after() if requires_2fa else 0,
            account_hint=self._account_hint,
            web_access_ok=web_ok,
            quota=quota,
            backend_name=self.service_name,
        )

    async def get_auth_state(self, *, include_quota: bool = True) -> AuthState:
        async with self._auth_lock:
            return await asyncio.to_thread(self._build_auth_state_sync, include_quota=include_quota)

    def _retry_after(self) -> int:
        return max(0, math.ceil(self._next_request - time.monotonic()))

    @staticmethod
    def _request_code(api: Any) -> TwoFactorDelivery:
        # pyicloud may have already initiated delivery during sign-in. Its public
        # request method reuses that challenge without sending a duplicate.
        if not api.request_2fa_code():
            if api.two_factor_delivery_method == "security_key":
                raise _auth_error(tr("msg.unsupported_key"))
            raise _auth_error(tr("msg.no_code_delivery"))
        method = api.two_factor_delivery_method
        return method if method in ("trusted_device", "sms") else "unknown"

    async def login(self, apple_id: str, password: str, *, remember: bool = True) -> AuthState:
        def _do_login() -> AuthState:
            temporary = None
            try:
                # The adapter writes tokens during its constructor. Isolate the directory
                # before login, never discover or reuse previous temporary directories.
                if not remember:
                    temporary = TemporaryDirectory(dir=self.sessions_dir, prefix="once-")
                api = self._service_factory(
                    apple_id.strip(),
                    password,
                    cookie_directory=temporary.name if temporary else str(self.sessions_dir),
                    # Interactive login must initiate Apple's challenge. A paused
                    # login can return an untrusted token without requesting a code.
                    pause_2fa=False,
                )
                delivery = self._request_code(api) if api.requires_2fa else None
                if not delivery and not api.is_trusted_session:
                    raise _auth_error(tr("msg.sign_in_unconfirmed"))
                if not remember:
                    self._forget_saved_session()
                self._release_session()
                self._remember = remember
                self._temporary_session = temporary
                temporary = None
                self._api = api
                self._delivery = delivery
                self._next_request = time.monotonic() + RESEND_INTERVAL if delivery else 0.0
                self._account_hint = apple_id.strip()
                if remember:
                    self._save_account_hint(self._account_hint)
                return self._build_auth_state_sync()
            except LLLargeError:
                raise
            except Exception as exc:
                raise _login_error(exc) from exc
            finally:
                if temporary is not None:
                    temporary.cleanup()

        async with self._auth_lock:
            return await asyncio.to_thread(_do_login)

    def _pending_2fa(self) -> Any:
        if self._api is None or not self._api.requires_2fa:
            raise _auth_error(tr("msg.no_challenge_sign_in"), 409)
        return self._api

    async def resend_2fa_code(self) -> AuthState:
        def _resend() -> AuthState:
            api = self._pending_2fa()
            if wait := self._retry_after():
                raise _auth_error(tr("msg.resend_delay", wait), 429)
            self._next_request = time.monotonic() + RESEND_INTERVAL
            # Retire the pending prompt first. Otherwise the service reports success
            # for the existing request. Never validate against the interim route.
            self._delivery = None
            try:
                api.use_existing_trusted_device_code()
                self._delivery = self._request_code(api)
            except RateLimitError as exc:
                if exc.retry_after:
                    self._next_request = max(self._next_request, time.monotonic() + exc.retry_after)
                raise
            except LLLargeError:
                raise
            except Exception as exc:
                error = _login_error(exc)
                if isinstance(error, RateLimitError) and error.retry_after:
                    self._next_request = max(
                        self._next_request, time.monotonic() + error.retry_after
                    )
                raise error from exc
            return self._build_auth_state_sync()

        async with self._auth_lock:
            return await asyncio.to_thread(_resend)

    async def submit_2fa_code(self, code: str) -> AuthState:
        def _do_2fa() -> AuthState:
            api = self._pending_2fa()
            if self._delivery is None:
                raise _auth_error(tr("msg.request_code_first"), 409)
            cleaned = code.strip()
            if not re.fullmatch("[0-9]{6}", cleaned):
                raise _auth_error(tr("msg.six_digits"), 400)
            try:
                ok = api.validate_2fa_code(cleaned)
                if not ok:
                    raise _auth_error(tr("msg.code_rejected"))
                if not api.is_trusted_session:
                    api.trust_session()
                if api.requires_2fa or not api.is_trusted_session:
                    raise _auth_error(tr("msg.sign_in_denied"))
                self._delivery = None
                return self._build_auth_state_sync()
            except ChallengeExpiredError as exc:
                self._delivery = None
                raise _auth_error(tr("msg.code_expired")) from exc
            except AuthExpiredError:
                raise
            except Exception as exc:
                self._delivery = None
                raise _login_error(exc) from exc

        async with self._auth_lock:
            return await asyncio.to_thread(_do_2fa)

    def _release_session(self) -> None:
        """Drop in-process state without revoking a remembered login on normal exit."""
        if isinstance(self._api, IpdService):
            self._api.session.close()
        self._api = None
        self._album_positions = OrderedDict()
        self._media = None
        self._account_hint = None
        self._reconciliation.clear_hints()
        self._confirmations.reset_timing()
        self._delivery = None
        self._next_request = 0.0
        with self._cache_lock:
            self._asset_cache.clear()
        if self._temporary_session is not None:
            self._temporary_session.cleanup()
            self._temporary_session = None

    async def close(self) -> None:
        async with self._auth_lock:
            await asyncio.to_thread(self._release_session)

    async def logout(self) -> None:
        def _do_logout() -> None:
            try:
                if self._api is not None:
                    self._api.logout()
            except Exception as exc:
                logger.info("Remote logout could not be confirmed: %s", type(exc).__name__)
            finally:
                try:
                    self._forget_saved_session()
                finally:
                    self._release_session()

        async with self._auth_lock:
            await asyncio.to_thread(_do_logout)

    def _require_api(self) -> Any:
        self._try_restore_session_sync()
        if self._api is None or self._api.requires_2fa or not self._api.is_trusted_session:
            raise AuthExpiredError(tr("msg.session_inactive"), http_status=401)
        return self._api

    def _cache_photo(self, asset_id: str, photo: Any) -> None:
        with self._cache_lock:
            self._asset_cache[asset_id] = photo
            self._asset_cache.move_to_end(asset_id)
            if len(self._asset_cache) > ASSET_CACHE_LIMIT:
                self._asset_cache.popitem(last=False)

    def _lookup_photo(self, asset_id: str) -> Any:
        api = self._require_api()
        with self._cache_lock:
            if asset_id in self._asset_cache:
                self._asset_cache.move_to_end(asset_id)
                return self._asset_cache[asset_id]
        album = self._photos(api).all
        if hasattr(album, "get"):
            candidate = album.get(asset_id)
            if candidate and (getattr(candidate, "id", None) or candidate.asset_id) == asset_id:
                return candidate
            return None
        return next(
            (
                p
                for p in album
                if (getattr(p, "id", None) or getattr(p, "asset_id", None)) == asset_id
            ),
            None,
        )

    def _photo_to_remote_asset(self, photo: Any, album_name: str | None = None) -> RemoteAsset:
        asset_id = str(getattr(photo, "id", None) or getattr(photo, "asset_id", ""))
        self._cache_photo(asset_id, photo)
        created_val = getattr(photo, "created", None) or getattr(photo, "asset_date", None)
        created_iso = (
            created_val.isoformat()
            if hasattr(created_val, "isoformat")
            else (str(created_val) if created_val else None)
        )
        item_type = str(getattr(photo, "item_type", "image") or "image").lower()
        is_live = bool(getattr(photo, "is_live_photo", False))
        media_type = (
            "live_photo"
            if is_live
            else ("video" if "movie" in item_type or "video" in item_type else "photo")
        )
        checksum: str | None = None
        video_checksum: str | None = None
        resources = (getattr(photo, "resources", {}) or {}) if is_live else {}
        live_video = resources.get("original_video")
        video_size = getattr(live_video, "size", None)
        master_rec = getattr(photo, "master_record", None)
        if hasattr(master_rec, "model_dump"):
            master_rec = master_rec.model_dump(by_alias=True)
        if isinstance(master_rec, dict):
            fields = master_rec.get("fields", {})
            res_orig = fields.get("resOriginalRes", {}).get("value", {})
            if isinstance(res_orig, dict):
                checksum = res_orig.get("fileChecksum")
            video = fields.get("resOriginalVidComplRes", {}).get("value")
            if isinstance(video, dict):
                video_checksum = video.get("fileChecksum")
                video_size = video_size or video.get("size")
        return RemoteAsset(
            remote_asset_id=asset_id,
            filename=str(getattr(photo, "filename", asset_id)),
            size_bytes=int(getattr(photo, "size", 0) or 0),
            checksum=checksum,
            created_at=created_iso,
            media_type=media_type,
            album=album_name,
            is_live_photo=is_live,
            live_video_size_bytes=video_size,
            live_video_checksum=video_checksum or getattr(live_video, "checksum", None),
            duration_seconds=getattr(photo, "duration_seconds", None),
        )

    @asynccontextmanager
    async def _media_reader(self) -> AsyncIterator[MediaReader]:
        # Reads must stay on the active login. A late request must never restore a session.
        api = self._api

        def active() -> bool:
            return (
                api is not None
                and self._api is api
                and api.is_trusted_session
                and not api.requires_2fa
            )

        try:
            if not active():
                raise AuthExpiredError("Gallery session ended", http_status=401)
            photos = await asyncio.to_thread(self._photos, api)
            if not active():
                raise AuthExpiredError("Gallery session changed", http_status=401)
            if self._media is None:
                self._media = MediaReader(photos, self.bandwidth, active)
            yield self._media
        except AuthExpiredError:
            if self._api is api and self._media is not None:
                self._media.invalidate()
            raise
        except (FileNotFoundError, LLLargeError):
            raise
        except Exception as exc:
            # Never propagate request exceptions containing signed URLs to the local API.
            error = _classify_icloud_exception(exc)
            if not isinstance(error, LLLargeError):
                error = TransientNetworkError("Gallery request failed")
            raise error from None

    async def preview(self, asset: RemoteAsset, *, large: bool = False) -> bytes:
        async with self._media_reader() as reader:
            return await reader.preview(asset, large)

    async def video_variants(self, asset: RemoteAsset) -> list[VideoVariant]:
        async with self._media_reader() as reader:
            return await reader.video_variants(asset)

    async def video_chunks(
        self, asset: RemoteAsset, variant: VideoVariant, start: int, end: int
    ) -> AsyncGenerator[bytes]:
        async with self._media_reader() as reader:
            async with aclosing(reader.video_chunks(asset, variant, start, end)) as chunks:
                async for chunk in chunks:
                    yield chunk

    async def catalog_cursor(self) -> str | None:
        # Capture before enumeration. A change during pagination must invalidate reuse.
        def capture() -> str | None:
            api = self._require_api()
            photos = self._photos(api)
            cursor = getattr(photos, "sync_cursor", None)
            token = cursor() if cursor else None
            self._reconciliation.set_cursor(api, token)
            return token

        try:
            return await asyncio.to_thread(capture)
        except Exception as exc:
            error = _classify_icloud_exception(exc)
            if isinstance(error, (AuthExpiredError, TransientNetworkError)):
                if error is exc:
                    raise
                raise error from exc
            return None

    async def catalog_unchanged(self, cursor: str) -> bool:
        def check() -> bool:
            photos = self._photos(self._require_api())
            # Stop at the first event, even a removal or an unknown record type.
            events = photos.iter_changes(since=cursor)
            return next(iter(events), None) is None

        try:
            return await asyncio.to_thread(check)
        except Exception as exc:
            error = _classify_icloud_exception(exc)
            if isinstance(error, (AuthExpiredError, TransientNetworkError)):
                if error is exc:
                    raise
                raise error from exc
            # The cursor may have expired. Fall back to the full metadata listing.
            return False

    async def _library_action[T](self, action: Callable[[PhotosLibrary], T]) -> T:
        # Keep reads and the conditional write on the exact session selected
        # by the job. Never restore credentials in the middle of an action.
        api = self._api

        def validate() -> None:
            if (
                api is None
                or self._api is not api
                or api.requires_2fa
                or not api.is_trusted_session
            ):
                raise AuthExpiredError("Photos session changed", http_status=401)

        def request(path: str, payload: dict) -> dict:
            validate()
            response = self._photos(api).cloudkit(path, payload)
            validate()
            return response

        try:
            library = PhotosLibrary(
                request,
                account=AuthState(account_hint=self._account_hint).account_key,
                positions=self._album_positions,
            )
            return await asyncio.to_thread(action, library)
        except LLLargeError:
            raise
        except Exception as exc:
            error = _classify_icloud_exception(exc)
            if not isinstance(error, LLLargeError):
                error = PermanentAssetError("Unsupported Photos library operation")
            raise error from exc

    async def list_albums(self) -> dict[str, str]:
        return await self._library_action(PhotosLibrary.list_albums)

    async def _album_write[T](self, action: Callable[[PhotosLibrary], T]) -> T:
        # Concurrent additions share the ordering cursor. Never run a queued
        # operation against an account that signed in while it was waiting.
        api = self._api
        async with self._album_lock:
            if not self._account_hint or self._api is not api:
                raise AuthExpiredError("Photos session changed", http_status=401)
            return await self._library_action(action)

    async def create_album(self, name: str, key: str) -> str:
        return await self._album_write(lambda lib: lib.create_album(name, key))

    async def find_created_album(self, key: str) -> str | None:
        return await self._library_action(lambda lib: lib.find_created_album(key))

    async def add_to_album(self, album_id: str, asset_id: str) -> bool:
        await self._album_write(lambda lib: lib.add_to_album(album_id, asset_id))
        return True

    async def album_contains(self, album_id: str, asset_id: str) -> bool:
        return await self._library_action(lambda lib: lib.album_contains(album_id, asset_id))

    async def is_favorite(self, asset_id: str) -> bool:
        return await self._library_action(lambda lib: lib.is_favorite(asset_id))

    async def mark_favorite(self, asset_id: str) -> None:
        await self._library_action(lambda lib: lib.mark_favorite(asset_id))

    async def iter_remote_assets(self) -> AsyncIterator[RemoteAsset]:
        try:
            album = await asyncio.to_thread(lambda: self._photos(self._require_api()).all)
            photos = iter(album)
            received = 0

            def batch() -> list[RemoteAsset]:
                return [self._photo_to_remote_asset(p) for p in islice(photos, 64)]

            while assets := await asyncio.to_thread(batch):
                received += len(assets)
                for asset in assets:
                    yield asset
            if hasattr(album, "__len__") and await asyncio.to_thread(len, album) > received:
                raise TransientNetworkError("Incomplete cloud catalog")
            if self._media is not None:
                self._media.invalidate()
        except LLLargeError:
            raise
        except Exception as exc:
            raise _classify_icloud_exception(exc) from exc

    def _hash_stream(self, api: Any, url: str, size: int) -> str:
        response = get_original(
            self._photos(api).session,
            url,
            pacer=self._pacer,
            stage="reconcile" if _reconciling.get() else "catalog",
        )
        with closing(response):
            _check_download_status(response)
            if response.status_code != 200:
                raise TransientNetworkError("Incomplete original during verification")
            digest = hashlib.sha256()
            received = 0
            for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                received += len(chunk)
                if received > size:
                    raise TransientNetworkError("Oversized original during verification")
                self.bandwidth.wait(len(chunk))
                digest.update(chunk)
            if received != size:
                raise TransientNetworkError("Incomplete original during verification")
            return digest.hexdigest()

    async def hash_original(self, asset: RemoteAsset, *, live_video: bool = False) -> str:
        def verify() -> str:
            api = self._require_api()
            photo = self._lookup_photo(asset.remote_asset_id)
            if not photo:
                raise TransientNetworkError("Missing original during verification")
            current = self._photo_to_remote_asset(photo)
            size = asset.live_video_size_bytes if live_video else asset.size_bytes
            url = photo.download_url("original_video" if live_video else "original")
            if (
                not url
                or not size
                or (
                    current.size_bytes,
                    current.checksum,
                    current.live_video_size_bytes,
                    current.live_video_checksum,
                )
                != (
                    asset.size_bytes,
                    asset.checksum,
                    asset.live_video_size_bytes,
                    asset.live_video_checksum,
                )
            ):
                raise TransientNetworkError("Original changed during verification")
            return self._hash_stream(api, url, size)

        try:
            return await asyncio.to_thread(verify)
        except LLLargeError:
            raise
        except Exception as exc:
            raise _classify_icloud_exception(exc) from exc

    async def check_registration(
        self,
        filename: str,
        size: int,
        sha256: str,
        *,
        can_poll: Callable[[], bool],
    ) -> str | None:
        token = _reconciling.set(True)
        try:
            if self._api is None:
                return None
            return await asyncio.to_thread(
                self._reconciliation.check_registration,
                self._api,
                filename,
                size,
                sha256,
                can_poll,
            )
        except Exception as exc:
            error = _classify_icloud_exception(exc)
            if not isinstance(error, LLLargeError):
                error = unconfirmed()
            error.upload_uncertain = True
            if error is exc:
                raise
            raise error from exc
        finally:
            _reconciling.reset(token)

    async def find_uploaded_file(self, filename: str, size: int, sha256: str) -> str | None:
        token = _reconciling.set(True)
        try:
            api = self._api
            if api is None:
                async with self._auth_lock:
                    api = await asyncio.to_thread(self._require_api)
            return await self._reconciliation.find(api, filename, size, sha256)
        except LLLargeError:
            raise
        except Exception as exc:
            raise _classify_icloud_exception(exc) from exc
        finally:
            _reconciling.reset(token)

    async def upload_file(
        self,
        source_path: Path,
        *,
        metadata: UploadMetadata | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult:
        size = to_os_path(source_path).stat().st_size
        if metadata:
            size = metadata.size(size)
        result = await self.register_upload(source_path, metadata=metadata, on_progress=on_progress)
        if isinstance(result, UploadReceipt):
            return await self.confirm_upload(result, size, can_poll=lambda: True)
        return result

    async def register_upload(
        self,
        source_path: Path,
        *,
        metadata: UploadMetadata | None = None,
        on_progress: ProgressCallback | None = None,
        can_send: Callable[[], bool] = lambda: True,
    ) -> UploadReceipt | UploadResult:
        def _do_upload() -> UploadReceipt | UploadResult:
            api = self._require_api()
            os_path = to_os_path(source_path)
            total = os_path.stat().st_size
            if metadata:
                total = metadata.size(total)
                metadata.capture_time()
            filename = metadata.name(source_path) if metadata else source_path.name
            body_read = False

            def progress(done: int, size: int) -> None:
                nonlocal body_read
                body_read |= done == size
                if on_progress:
                    on_progress(done, size)

            if on_progress:
                on_progress(0, total)
            try:
                photos = self._photos(api)
                with monitor_upload(photos.session, os_path, total, self.bandwidth, progress):
                    if callable(getattr(photos, "upload_file", None)):
                        receipt = (
                            photos.upload_file(os_path, metadata=metadata)
                            if metadata
                            else photos.upload_file(os_path)
                        )
                        body_read = True
                        if not isinstance(receipt, UploadReceipt):
                            raise unconfirmed()
                        if not receipt.reused_upload:
                            progress(total, total)
                        return receipt
                    if metadata:
                        raise PermanentAssetError("Upload metadata unsupported by this transport")
                    asset = photos.upload(str(os_path))
            except (ConfirmationDeferred, RequestDeferred):
                # Admission failed locally, before sending the registration.
                raise
            except Exception as exc:
                error = _classify_icloud_exception(exc)
                if body_read or getattr(exc, "registration_started", False):
                    available = self._reconciliation.remember_hint(
                        api,
                        filename,
                        total,
                        getattr(exc, "receipt_hint", None),
                        getattr(exc, "original_checksum", None),
                    )
                    if not isinstance(error, LLLargeError):
                        error = unconfirmed()
                    error.upload_uncertain = True
                    if (
                        isinstance(error, ServiceUnavailableError)
                        and getattr(exc, "registration_started", False)
                        and available
                    ):
                        error.registration_check_available = True
                        if not isinstance(getattr(exc, "receipt_hint", None), UploadReceipt):
                            self._pacer.registration_event("checksum_hint")
                if error is exc:
                    raise
                raise error from exc

            remote_id = str(
                getattr(asset, "id", None) or getattr(asset, "asset_id", None) or ""
            ).strip()
            remote_size = getattr(asset, "size", None)
            if not remote_id or remote_size is None or int(remote_size) != total:
                # A synchronous provider can return None even after registration (indexing timeout).
                # Blind retries could submit the same file repeatedly.
                error = PermanentAssetError(
                    "iCloud did not confirm asset ID and original size",
                    user_message=tr("msg.upload_unverified"),
                )
                error.upload_uncertain = True
                raise error
            if on_progress:
                on_progress(total, total)
            self._cache_photo(remote_id, asset)
            return UploadResult(
                remote_asset_id=remote_id,
                verified=True,
                remote_size_bytes=int(remote_size),
            )

        token = _can_send.set(can_send)
        try:
            return await asyncio.to_thread(_do_upload)
        finally:
            _can_send.reset(token)

    async def confirm_upload(
        self,
        receipt: UploadReceipt,
        expected_size: int,
        *,
        can_poll: Callable[[], bool],
    ) -> UploadResult:
        try:
            client = await asyncio.to_thread(lambda: self._photos(self._require_api()))
            return await self._confirmations.confirm(client, receipt, expected_size, can_poll)
        except ConfirmationDeferred:
            raise
        except Exception as exc:
            error = _classify_icloud_exception(exc)
            if not isinstance(error, LLLargeError):
                error = unconfirmed()
            error.upload_uncertain = True
            if error is exc:
                raise
            raise error from exc

    async def upload_live_photo_pair(
        self,
        still_path: Path,
        video_path: Path,
        *,
        content_identifier: str | None = None,
        confirmed_still_id: str | None = None,
        on_still_confirmed: Callable[[str], None] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult:
        still_size = to_os_path(still_path).stat().st_size
        video_size = to_os_path(video_path).stat().st_size
        combined = still_size + video_size

        if not confirmed_still_id:
            still = await self.upload_file(
                still_path,
                on_progress=(lambda d, _: on_progress(d, combined)) if on_progress else None,
            )
            confirmed_still_id = still.remote_asset_id
            if on_still_confirmed:
                on_still_confirmed(confirmed_still_id)
        video = await self.upload_file(
            video_path,
            on_progress=(
                (lambda d, _: on_progress(still_size + d, combined)) if on_progress else None
            ),
        )
        return UploadResult(
            remote_asset_id=confirmed_still_id,
            companion_remote_asset_id=video.remote_asset_id,
            verified=True,
            remote_size_bytes=combined,
        )

    async def download_asset(
        self,
        remote_asset_id: str,
        part_target_path: Path,
        *,
        resume_offset: int = 0,
        live_video: bool = False,
        expected_fingerprint: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> int:
        def _do_download() -> int:
            api = self._require_api()
            photo = self._lookup_photo(remote_asset_id)
            if photo is None:
                raise PermanentAssetError(tr("msg.item_missing", remote_asset_id), http_status=404)

            resource = "original_video" if live_video else "original"
            meta = self._photo_to_remote_asset(photo)
            fingerprint = meta.live_video_checksum if live_video else meta.checksum
            if expected_fingerprint and expected_fingerprint != fingerprint:
                raise PermanentAssetError(
                    "Original changed after scan",
                    user_message=tr("msg.item_changed"),
                )
            url = photo.download_url(resource)
            if not url:
                raise PermanentAssetError(
                    "Original resource unavailable",
                    http_status=404,
                    user_message=(
                        tr("msg.live_video_missing")
                        if live_video
                        else tr("msg.original_link_missing")
                    ),
                )

            expected = (meta.live_video_size_bytes or 0) if live_video else meta.size_bytes
            offset = resume_offset
            part_target_path.parent.mkdir(parents=True, exist_ok=True)
            target = to_os_path(part_target_path)
            # Keep one descriptor across CDN segments. Never truncate a known prefix
            # until the server has supplied a valid full response.
            existing = target.exists()
            with open(target, "r+b" if existing else "x+b") as output:
                while True:
                    response = get_original(
                        self._photos(api).session,
                        url,
                        offset=offset,
                        pacer=self._pacer,
                        stage="download",
                    )
                    with closing(response):
                        _check_download_status(response)
                        start, stop, expected = _download_bounds(response, offset, expected)
                        if start:
                            if output.seek(0, 2) != start:
                                raise TransientNetworkError("Partial size changed")
                        elif existing or offset:
                            output.seek(0)
                            output.truncate()
                        written = start
                        for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                            if not chunk:
                                continue
                            if written + len(chunk) > stop:
                                raise TransientNetworkError("Oversized download")
                            self.bandwidth.wait(len(chunk))
                            output.write(chunk)
                            written += len(chunk)
                            if on_progress:
                                on_progress(written, expected)
                        if written != stop:
                            raise TransientNetworkError("Incomplete download")
                    if written == expected:
                        return written
                    offset = written

        try:
            return await asyncio.to_thread(_do_download)
        except LLLargeError:
            raise
        except Exception as exc:
            raise _classify_icloud_exception(exc) from exc

    async def verify_asset(self, remote_asset_id: str) -> RemoteAsset | None:
        try:
            photo = await asyncio.to_thread(self._lookup_photo, remote_asset_id)
            return self._photo_to_remote_asset(photo) if photo is not None else None
        except LLLargeError:
            raise
        except Exception as exc:
            raise _classify_icloud_exception(exc) from exc

    async def health_check(self) -> bool:
        def _ping() -> bool:
            try:
                r = requests.head("https://setup.icloud.com", timeout=5)
                return r.status_code < 500
            except Exception:
                return False

        return await asyncio.to_thread(_ping)

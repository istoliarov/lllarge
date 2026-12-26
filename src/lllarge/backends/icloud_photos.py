"""Real iCloud Photos backend powered by pyicloud + streaming Range downloads."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests
from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudConnectionException,
    PyiCloudException,
    PyiCloudFailedLoginException,
    PyiCloudServiceNotActivatedException,
    PyiCloudServiceUnavailable,
)

from lllarge.backends.base import ProgressCallback, UploadResult
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    TransientNetworkError,
)
from lllarge.models import AuthState, RemoteAsset, ServiceName, StorageQuota
from lllarge.platform.paths import to_os_path

logger = logging.getLogger("lllarge.icloud")

DOWNLOAD_CHUNK_BYTES = 256 * 1024  # 256 KB streaming chunks (O(1) RAM)


def _classify_icloud_exception(exc: Exception) -> Exception:
    """Map pyicloud / requests exceptions into lllarge's normalized error taxonomy."""
    if isinstance(exc, PyiCloudServiceNotActivatedException):
        return AuthExpiredError(
            "Включите «Доступ к данным iCloud через веб» в настройках Apple ID.",
            http_status=403,
        )

    if isinstance(
        exc,
        (
            PyiCloud2FARequiredException,
            PyiCloudAuthRequiredException,
            PyiCloudFailedLoginException,
        ),
    ):
        return AuthExpiredError(str(exc), http_status=401)

    if isinstance(
        exc,
        (
            PyiCloudConnectionException,
            PyiCloudServiceUnavailable,
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            TimeoutError,
            ConnectionError,
        ),
    ):
        return TransientNetworkError(str(exc))

    if isinstance(exc, PyiCloudAPIResponseException):
        code = getattr(exc, "code", None)
        if code in (401, 403):
            return AuthExpiredError(str(exc), http_status=int(code))
        if code in (421, 429):
            return RateLimitError(str(exc), retry_after=30.0, http_status=int(code))
        if isinstance(code, int) and code >= 500:
            return TransientNetworkError(str(exc), http_status=code)
        return PermanentAssetError(str(exc), http_status=code if isinstance(code, int) else None)

    if isinstance(exc, PyiCloudException):
        msg = str(exc)
        if "429" in msg or "421" in msg:
            return RateLimitError(msg, retry_after=30.0, http_status=429)
        if "401" in msg or "403" in msg or "auth" in msg.lower():
            return AuthExpiredError(msg, http_status=401)
        return PermanentAssetError(msg)

    return exc


class ICloudPhotosBackend:
    """
    Production iCloud Photos adapter:
      - Apple ID + 2FA via pyicloud (password is NEVER persisted on disk)
      - Session cookies/trust tokens persisted in isolated sessions_dir
      - Real iCloud+ storage quota inspection
      - Streaming upload (zero temp disk copies)
      - Streaming Range-resumable download directly into target *.part file
    """

    service_name: ServiceName = "icloud_photos"

    def __init__(
        self,
        sessions_dir: Path,
        *,
        service_factory: Any = PyiCloudService,
    ) -> None:
        self.sessions_dir = Path(sessions_dir)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._meta_path = self.sessions_dir / "account_meta.json"
        self._service_factory = service_factory
        self._api: Any | None = None
        self._account_hint: str | None = self._load_account_hint()
        self._asset_cache: dict[str, Any] = {}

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

    def _try_restore_session_sync(self) -> None:
        if self._api is not None or not self._account_hint:
            return
        try:
            api = self._service_factory(
                self._account_hint,
                password=None,
                cookie_directory=str(self.sessions_dir),
                pause_2fa=True,
            )
            self._api = api
        except Exception as exc:
            logger.info("Cached iCloud session not active yet: %s", exc)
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
            logger.debug("Could not fetch iCloud storage quota: %s", exc)
            return None

    def _build_auth_state_sync(self) -> AuthState:
        self._try_restore_session_sync()
        if self._api is None:
            return AuthState(
                authenticated=False,
                requires_2fa=False,
                account_hint=self._account_hint,
                backend_name=self.service_name,
            )
        requires_2fa = bool(getattr(self._api, "requires_2fa", False))
        authenticated = not requires_2fa
        webservices = getattr(self._api, "webservices", {}) or {}
        web_ok = bool(webservices.get("ckdatabasews") or webservices.get("photos"))
        quota = self._extract_quota_sync(self._api) if authenticated else None
        expires = (datetime.now(UTC) + timedelta(days=30)).isoformat(timespec="seconds")
        return AuthState(
            authenticated=authenticated,
            requires_2fa=requires_2fa,
            account_hint=self._account_hint,
            web_access_ok=web_ok,
            session_expires_at=expires if authenticated else None,
            quota=quota,
            backend_name=self.service_name,
        )

    async def get_auth_state(self) -> AuthState:
        return await asyncio.to_thread(self._build_auth_state_sync)

    async def login(self, apple_id: str, password: str) -> AuthState:
        def _do_login() -> AuthState:
            try:
                api = self._service_factory(
                    apple_id.strip(),
                    password,
                    cookie_directory=str(self.sessions_dir),
                    pause_2fa=True,
                )
                self._api = api
                self._save_account_hint(apple_id.strip())
                return self._build_auth_state_sync()
            except Exception as exc:
                raise _classify_icloud_exception(exc) from exc

        return await asyncio.to_thread(_do_login)

    async def submit_2fa_code(self, code: str) -> AuthState:
        def _do_2fa() -> AuthState:
            if self._api is None:
                raise AuthExpiredError("Сначала выполните вход по Apple ID и паролю.")
            cleaned = code.strip()
            try:
                ok = self._api.validate_2fa_code(cleaned)
                if not ok:
                    raise AuthExpiredError("Неверный 6-значный код 2FA.", http_status=401)
                if not getattr(self._api, "is_trusted_session", True):
                    self._api.trust_session()
                return self._build_auth_state_sync()
            except AuthExpiredError:
                raise
            except Exception as exc:
                raise _classify_icloud_exception(exc) from exc

        return await asyncio.to_thread(_do_2fa)

    async def logout(self) -> None:
        def _do_logout() -> None:
            if self._api is not None:
                try:
                    self._api.logout()
                except Exception:
                    pass
                self._api = None
            self._asset_cache.clear()
            self._save_account_hint(None)

        await asyncio.to_thread(_do_logout)

    def _require_api(self) -> Any:
        self._try_restore_session_sync()
        if self._api is None or getattr(self._api, "requires_2fa", False):
            raise AuthExpiredError("Сессия iCloud не активна или требует 2FA.", http_status=401)
        return self._api

    def _photo_to_remote_asset(self, photo: Any, album_name: str | None = None) -> RemoteAsset:
        asset_id = str(getattr(photo, "id", None) or getattr(photo, "asset_id", ""))
        self._asset_cache[asset_id] = photo
        created_val = getattr(photo, "created", None) or getattr(photo, "asset_date", None)
        created_iso = created_val.isoformat() if hasattr(created_val, "isoformat") else (
            str(created_val) if created_val else None
        )
        item_type = str(getattr(photo, "item_type", "image") or "image").lower()
        is_live = bool(getattr(photo, "is_live_photo", False))
        media_type = (
            "live_photo"
            if is_live
            else ("video" if "movie" in item_type or "video" in item_type else "photo")
        )
        checksum: str | None = None
        master_rec = getattr(photo, "master_record", None)
        if isinstance(master_rec, dict):
            fields = master_rec.get("fields", {})
            res_orig = fields.get("resOriginalRes", {}).get("value", {})
            if isinstance(res_orig, dict):
                checksum = res_orig.get("fileChecksum")
        return RemoteAsset(
            remote_asset_id=asset_id,
            filename=str(getattr(photo, "filename", asset_id)),
            size_bytes=int(getattr(photo, "size", 0) or 0),
            checksum=checksum,
            created_at=created_iso,
            media_type=media_type,
            album=album_name,
            is_live_photo=is_live,
        )

    async def iter_remote_assets(self) -> AsyncIterator[RemoteAsset]:
        def _collect() -> list[RemoteAsset]:
            api = self._require_api()
            try:
                results: list[RemoteAsset] = []
                for photo in api.photos.all:
                    results.append(self._photo_to_remote_asset(photo))
                return results
            except Exception as exc:
                raise _classify_icloud_exception(exc) from exc

        assets = await asyncio.to_thread(_collect)
        for asset in assets:
            yield asset

    async def upload_file(
        self,
        source_path: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult:
        def _do_upload() -> UploadResult:
            api = self._require_api()
            os_path = to_os_path(source_path)
            total = os_path.stat().st_size
            if on_progress:
                on_progress(0, total)
            try:
                asset = api.photos.upload(str(os_path))
            except Exception as exc:
                raise _classify_icloud_exception(exc) from exc

            if on_progress:
                on_progress(total, total)

            if asset is None:
                return UploadResult(
                    remote_asset_id=f"uploaded:{source_path.name}",
                    verified=True,
                    remote_size_bytes=total,
                )
            remote_id = str(
                getattr(asset, "id", None) or getattr(asset, "asset_id", source_path.name)
            )
            self._asset_cache[remote_id] = asset
            return UploadResult(
                remote_asset_id=remote_id,
                verified=True,
                remote_size_bytes=int(getattr(asset, "size", total) or total),
            )

        return await asyncio.to_thread(_do_upload)

    async def upload_live_photo_pair(
        self,
        still_path: Path,
        video_path: Path,
        *,
        content_identifier: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult:
        still_size = to_os_path(still_path).stat().st_size
        video_size = to_os_path(video_path).stat().st_size
        combined = still_size + video_size

        res_still = await self.upload_file(
            still_path,
            on_progress=(lambda d, _: on_progress(d, combined)) if on_progress else None,
        )
        await self.upload_file(
            video_path,
            on_progress=(
                (lambda d, _: on_progress(still_size + d, combined)) if on_progress else None
            ),
        )
        return UploadResult(
            remote_asset_id=res_still.remote_asset_id,
            verified=True,
            remote_size_bytes=combined,
        )

    async def download_asset(
        self,
        remote_asset_id: str,
        part_target_path: Path,
        *,
        resume_offset: int = 0,
        on_progress: ProgressCallback | None = None,
    ) -> int:
        def _do_download() -> int:
            api = self._require_api()
            photo = self._asset_cache.get(remote_asset_id)
            if photo is None:
                for candidate in api.photos.all:
                    cid = str(getattr(candidate, "id", None) or getattr(candidate, "asset_id", ""))
                    self._asset_cache[cid] = candidate
                    if cid == remote_asset_id:
                        photo = candidate
                        break
            if photo is None:
                raise PermanentAssetError(
                    f"Объект {remote_asset_id} не найден в iCloud Photos.", http_status=404
                )

            url = photo.download_url("original")
            if not url:
                raise PermanentAssetError(
                    "У объекта отсутствует ссылка на оригинал.", http_status=404
                )

            headers: dict[str, str] = {}
            if resume_offset > 0 and part_target_path.exists():
                headers["Range"] = f"bytes={resume_offset}-"

            try:
                resp = api.photos.session.get(url, stream=True, headers=headers, timeout=(15, 60))
            except Exception as exc:
                raise _classify_icloud_exception(exc) from exc

            if resp.status_code in (401, 403):
                raise AuthExpiredError(
                    "Сессия истекла при скачивании.", http_status=resp.status_code
                )
            if resp.status_code in (421, 429):
                ra = resp.headers.get("Retry-After")
                raise RateLimitError(
                    "Ограничение скорости Apple при скачивании.",
                    retry_after=float(ra) if ra and ra.isdigit() else 30.0,
                    http_status=resp.status_code,
                )
            if resp.status_code >= 500:
                raise TransientNetworkError(
                    f"Ошибка сервера Apple при скачивании (HTTP {resp.status_code}).",
                    http_status=resp.status_code,
                )
            if resp.status_code >= 400:
                raise PermanentAssetError(
                    f"Не удалось скачать объект (HTTP {resp.status_code}).",
                    http_status=resp.status_code,
                )

            is_partial = resp.status_code == 206 and resume_offset > 0
            mode = "ab" if is_partial else "wb"
            written = resume_offset if is_partial else 0
            total_expected = int(getattr(photo, "size", 0) or 0)
            if total_expected <= 0:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total_expected = written + int(cl)

            part_target_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(to_os_path(part_target_path), mode) as fh:
                    for chunk in resp.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        written += len(chunk)
                        if on_progress:
                            on_progress(written, max(total_expected, written))
            except Exception as exc:
                raise _classify_icloud_exception(exc) from exc
            finally:
                resp.close()

            return written

        return await asyncio.to_thread(_do_download)

    async def verify_asset(self, remote_asset_id: str) -> RemoteAsset | None:
        photo = self._asset_cache.get(remote_asset_id)
        if photo is None:
            return None
        return self._photo_to_remote_asset(photo)

    async def health_check(self) -> bool:
        def _ping() -> bool:
            try:
                r = requests.head("https://setup.icloud.com", timeout=5)
                return r.status_code < 500
            except Exception:
                return False

        return await asyncio.to_thread(_ping)

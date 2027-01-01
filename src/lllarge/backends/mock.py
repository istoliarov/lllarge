"""Deterministic mock backend with fault injection for comprehensive testing."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path

from lllarge.backends.bandwidth import BandwidthLimiter
from lllarge.backends.base import ProgressCallback, UploadResult, VideoVariant
from lllarge.backends.smart_switch import UploadMetadata
from lllarge.backends.upload_stream import open_upload
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    TransientNetworkError,
)
from lllarge.i18n import tr
from lllarge.models import AuthState, RemoteAsset, ServiceName, StorageQuota
from lllarge.platform.paths import to_os_path

MOCK_CHUNK_SIZE = 64 * 1024


@dataclass
class _Library:
    albums: dict[str, str] = field(default_factory=dict)
    creation_keys: dict[str, str] = field(default_factory=dict)
    members: set[tuple[str, str]] = field(default_factory=set)
    favorites: set[str] = field(default_factory=set)


@dataclass
class FaultRule:
    """Inject a specific failure for the first N attempts matching a filename/asset_id."""

    # 'transient' | 'rate_limit' | 'auth_expired' | 'permanent' | 'partial_download'
    error_type: str
    times: int = 1
    retry_after: float = 0.01
    http_status: int | None = None
    message: str = "Injected fault"
    partial_bytes: int = 16
    triggered: int = field(default=0, init=False)


class MockFaultInjectionBackend:
    """
    In-memory streaming backend supporting realistic fault injection:
      - streaming read (verifies zero temp files & chunked reading)
      - Range-resumable partial downloads
      - transient network drops, HTTP 429 Retry-After, PAUSED_AUTH 2FA expiry, permanent quarantine
    """

    service_name: ServiceName = "mock"
    smart_features = frozenset({"albums", "favorites", "clips", "dates", "live_pair"})

    def __init__(
        self,
        *,
        authenticated: bool = True,
        require_2fa_on_login: bool = True,
        quota_total: int = 2_000_000_000_000,
        quota_used: int = 580_000_000_000,
        transfer_delay: float = 0.0,
    ) -> None:
        self.bandwidth = BandwidthLimiter()
        self._authenticated = authenticated
        self._remember = True
        self._requires_2fa = False
        self._require_2fa_on_login = require_2fa_on_login
        self._account_hint = "user@icloud.com" if authenticated else None
        self._quota_total = quota_total
        self._quota_used = quota_used
        self.transfer_delay = transfer_delay
        self.healthy = True

        self.remote_assets: dict[str, RemoteAsset] = {}
        self._libraries: dict[str, _Library] = {}
        self.library_writes: list[str] = []
        self.remote_payloads: dict[str, bytes] = {}
        self.live_videos: dict[str, bytes] = {}
        self.previews: dict[str, bytes] = {}
        self.large_previews: dict[str, bytes] = {}
        self.videos: dict[str, dict[str, bytes]] = {}
        self.uploaded_pairs: list[tuple[str, str, str | None]] = []
        self.faults: dict[str, FaultRule] = {}  # keyed by filename or remote_asset_id
        self.upload_calls: list[str] = []
        self.hash_calls: list[tuple[str, bool]] = []
        self.download_calls: list[tuple[str, int]] = []  # (asset_id, resume_offset)
        self.max_chunk_seen: int = 0

    def seed_remote_asset(
        self,
        *,
        asset_id: str,
        filename: str,
        payload: bytes,
        created_at: str = "2023-08-27T11:57:00Z",
        media_type: str = "photo",
        album: str | None = None,
        is_live_photo: bool = False,
        live_video: bytes | None = None,
        duration_seconds: int | None = None,
    ) -> RemoteAsset:
        checksum = hashlib.sha256(payload).hexdigest()
        asset = RemoteAsset(
            remote_asset_id=asset_id,
            filename=filename,
            size_bytes=len(payload),
            checksum=checksum,
            created_at=created_at,
            media_type=media_type,
            album=album,
            duration_seconds=duration_seconds,
            is_live_photo=is_live_photo or live_video is not None,
            live_video_size_bytes=len(live_video) if live_video is not None else None,
            live_video_checksum=hashlib.sha256(live_video).hexdigest() if live_video else None,
        )
        if live_video is not None:
            self.live_videos[asset_id] = live_video
        self.remote_assets[asset_id] = asset
        self.remote_payloads[asset_id] = payload
        if album and self._authenticated and self._account_hint:
            library = self._library()
            album_id = f"seed-{hashlib.sha256(album.encode()).hexdigest()}"
            library.albums[album_id] = album
            library.members.add((album_id, asset_id))
        return asset

    def _library(self, asset_id: str | None = None) -> _Library:
        if not self._authenticated or not self._account_hint:
            raise AuthExpiredError(tr("msg.sign_in_first"))
        if asset_id is not None and asset_id not in self.remote_assets:
            raise PermanentAssetError("Unknown asset")
        return self._libraries.setdefault(self._account_hint.strip().casefold(), _Library())

    async def list_albums(self) -> dict[str, str]:
        library = self._library()
        self._maybe_trigger_fault("list_albums")
        return library.albums.copy()

    async def create_album(self, name: str, key: str) -> str:
        library = self._library()
        if not name.strip() or not key.strip():
            raise PermanentAssetError("Missing album name or creation key")
        if album_id := library.creation_keys.get(key):
            if library.albums.get(album_id) != name:
                raise PermanentAssetError("Album changed")
            return album_id
        self._maybe_trigger_fault("create_album")
        album_id = f"album-{uuid.uuid4().hex}"
        library.albums[album_id] = name
        library.creation_keys[key] = album_id
        self.library_writes.append("create_album")
        self._maybe_trigger_fault("after_create_album")
        return album_id

    async def find_created_album(self, key: str) -> str | None:
        library = self._library()
        self._maybe_trigger_fault("find_created_album")
        album_id = library.creation_keys.get(key)
        return album_id if album_id in library.albums else None

    async def album_contains(self, album_id: str, asset_id: str) -> bool:
        library = self._library(asset_id)
        self._maybe_trigger_fault("album_contains")
        if album_id not in library.albums:
            raise PermanentAssetError("Unknown album")
        return (album_id, asset_id) in library.members

    async def add_to_album(self, album_id: str, asset_id: str) -> bool:
        if not await self.album_contains(album_id, asset_id):
            self._maybe_trigger_fault("add_to_album")
            self._library(asset_id).members.add((album_id, asset_id))
            self.library_writes.append("add_to_album")
            self._maybe_trigger_fault("after_add_to_album")
            return await self.album_contains(album_id, asset_id)
        return True

    async def is_favorite(self, asset_id: str) -> bool:
        library = self._library(asset_id)
        self._maybe_trigger_fault("is_favorite")
        return asset_id in library.favorites

    async def mark_favorite(self, asset_id: str) -> None:
        if not await self.is_favorite(asset_id):
            self._maybe_trigger_fault("mark_favorite")
            self._library(asset_id).favorites.add(asset_id)
            self.library_writes.append("mark_favorite")
            self._maybe_trigger_fault("after_mark_favorite")

    def add_fault(self, key: str, rule: FaultRule) -> None:
        self.faults[key] = rule

    def _maybe_trigger_fault(self, key: str) -> FaultRule | None:
        rule = self.faults.get(key)
        if rule is None or rule.triggered >= rule.times:
            return None
        rule.triggered += 1
        if rule.error_type == "transient":
            raise TransientNetworkError(rule.message, http_status=rule.http_status or 504)
        if rule.error_type == "rate_limit":
            raise RateLimitError(
                rule.message,
                retry_after=rule.retry_after,
                http_status=rule.http_status or 429,
            )
        if rule.error_type == "auth_expired":
            self._authenticated = False
            self._requires_2fa = True
            raise AuthExpiredError(rule.message, http_status=401)
        if rule.error_type == "permanent":
            raise PermanentAssetError(rule.message, http_status=rule.http_status or 400)
        return rule

    async def get_auth_state(self, *, include_quota: bool = True) -> AuthState:
        quota = (
            StorageQuota(
                total_bytes=self._quota_total,
                used_bytes=self._quota_used,
                available_bytes=max(0, self._quota_total - self._quota_used),
                over_quota=self._quota_used >= self._quota_total,
                almost_full=self._quota_used >= int(self._quota_total * 0.9),
            )
            if self._authenticated and include_quota
            else None
        )
        return AuthState(
            authenticated=self._authenticated,
            remember=self._remember,
            requires_2fa=self._requires_2fa,
            two_factor_delivery="mock" if self._requires_2fa else None,
            account_hint=self._account_hint,
            web_access_ok=True if self._authenticated else None,
            session_expires_at="2027-01-25T00:00:00Z" if self._authenticated else None,
            quota=quota,
            backend_name=self.service_name,
        )

    async def login(self, apple_id: str, password: str, *, remember: bool = True) -> AuthState:
        if not apple_id or not password:
            raise AuthExpiredError(tr("msg.bad_credentials"), http_status=401)
        self._account_hint = apple_id
        self._remember = remember
        if self._require_2fa_on_login:
            self._authenticated = False
            self._requires_2fa = True
        else:
            self._authenticated = True
            self._requires_2fa = False
        return await self.get_auth_state()

    async def resend_2fa_code(self) -> AuthState:
        if not self._requires_2fa:
            raise AuthExpiredError(tr("msg.no_challenge"), http_status=409)
        return await self.get_auth_state()

    async def submit_2fa_code(self, code: str) -> AuthState:
        if not self._requires_2fa:
            raise AuthExpiredError(tr("msg.no_challenge"), http_status=409)
        if len(code.strip()) != 6 or not code.strip().isascii() or not code.strip().isdigit():
            raise AuthExpiredError(tr("msg.invalid_2fa"), http_status=401)
        self._authenticated = True
        self._requires_2fa = False
        return await self.get_auth_state()

    async def logout(self) -> None:
        self._authenticated = False
        self._requires_2fa = False
        self._account_hint = None

    async def close(self) -> None:
        await self.logout()

    async def catalog_cursor(self) -> str | None:
        return None

    async def catalog_unchanged(self, cursor: str) -> bool:
        return False

    async def iter_remote_assets(self) -> AsyncIterator[RemoteAsset]:
        if not self._authenticated:
            raise AuthExpiredError(tr("msg.sign_in_first"))
        for asset in list(self.remote_assets.values()):
            yield asset

    async def preview(self, asset: RemoteAsset, *, large: bool = False) -> bytes:
        key = asset.remote_asset_id
        self._maybe_trigger_fault(key)
        if large and key in self.large_previews:
            return self.large_previews[key]
        if key not in self.previews:
            raise FileNotFoundError
        return self.previews[key]

    def _versions(self, key: str) -> dict[str, bytes]:
        return {**self.videos.get(key, {}), "original": self.remote_payloads[key]}

    async def video_variants(self, asset: RemoteAsset) -> list[VideoVariant]:
        key = asset.remote_asset_id
        self._maybe_trigger_fault(key)
        return [
            VideoVariant(quality, len(data), "video/mp4", hashlib.sha256(data).hexdigest())
            for quality, data in self._versions(key).items()
        ]

    async def video_chunks(
        self, asset: RemoteAsset, variant: VideoVariant, start: int, end: int
    ) -> AsyncGenerator[bytes]:
        key = asset.remote_asset_id
        if variant not in await self.video_variants(asset):
            raise FileNotFoundError
        data = self._versions(key)[variant.quality]
        for offset in range(start, end + 1, MOCK_CHUNK_SIZE):
            if not self._authenticated:
                raise AuthExpiredError(tr("msg.sign_in_first"))
            if self.transfer_delay:
                await asyncio.sleep(self.transfer_delay)
            yield data[offset : min(end + 1, offset + MOCK_CHUNK_SIZE)]

    async def hash_original(self, asset: RemoteAsset, *, live_video: bool = False) -> str:
        self.hash_calls.append((asset.remote_asset_id, live_video))
        self._maybe_trigger_fault(asset.remote_asset_id)
        payload = (self.live_videos if live_video else self.remote_payloads)[asset.remote_asset_id]
        if len(payload) != (asset.live_video_size_bytes if live_video else asset.size_bytes):
            raise TransientNetworkError("Incomplete original")
        return hashlib.sha256(payload).hexdigest()

    async def find_uploaded_file(self, filename: str, size: int, sha256: str) -> str | None:
        async for asset in self.iter_remote_assets():
            if asset.filename == filename and asset.size_bytes == size and asset.checksum == sha256:
                return asset.remote_asset_id
        return None

    async def upload_file(
        self,
        source_path: Path,
        *,
        metadata: UploadMetadata | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult:
        if not self._authenticated:
            raise AuthExpiredError(tr("msg.session_expired"))
        os_path = to_os_path(source_path)
        stat = os_path.stat()
        filename = metadata.name(source_path) if metadata else source_path.name
        total = metadata.size(stat.st_size) if metadata else stat.st_size
        capture = metadata.capture_time() if metadata else None
        self.upload_calls.append(filename)
        self._maybe_trigger_fault(filename)

        hasher = hashlib.sha256()
        sent = 0
        payload_buf = bytearray()

        with open_upload(os_path, stat, metadata) as fh:
            while chunk := fh.read(MOCK_CHUNK_SIZE):
                await self.bandwidth.wait_async(len(chunk))
                self.max_chunk_seen = max(self.max_chunk_seen, len(chunk))
                hasher.update(chunk)
                # Keep small test payloads for download verification
                if total <= 5 * 1024 * 1024:
                    payload_buf.extend(chunk)
                sent += len(chunk)
                if on_progress:
                    on_progress(sent, total)
                if self.transfer_delay > 0:
                    await asyncio.sleep(self.transfer_delay)

        if sent != total:
            raise PermanentAssetError("Incomplete media stream")
        checksum = hasher.hexdigest()
        asset_id = f"mock-{uuid.uuid4().hex[:10]}"
        self._quota_used += total
        asset = RemoteAsset(
            remote_asset_id=asset_id,
            filename=filename,
            created_at=capture.astimezone(UTC).isoformat(timespec="milliseconds")
            if capture
            else None,
            size_bytes=total,
            checksum=checksum,
            media_type="video" if Path(filename).suffix.lower() in {".mov", ".mp4"} else "photo",
        )
        self.remote_assets[asset_id] = asset
        if total <= 5 * 1024 * 1024:
            self.remote_payloads[asset_id] = bytes(payload_buf)
        return UploadResult(
            remote_asset_id=asset_id,
            verified=True,
            remote_checksum=checksum,
            remote_size_bytes=total,
        )

    async def register_upload(
        self,
        source_path: Path,
        *,
        metadata: UploadMetadata | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult:
        return await self.upload_file(source_path, metadata=metadata, on_progress=on_progress)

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
        if not self._authenticated:
            raise AuthExpiredError(tr("msg.session_expired"))
        s_size = to_os_path(still_path).stat().st_size
        v_size = to_os_path(video_path).stat().st_size
        combined_total = s_size + v_size

        def _p1(done: int, _: int) -> None:
            if on_progress:
                on_progress(done, combined_total)

        def _p2(done: int, _: int) -> None:
            if on_progress:
                on_progress(s_size + done, combined_total)

        if not confirmed_still_id:
            still = await self.upload_file(still_path, on_progress=_p1)
            confirmed_still_id = still.remote_asset_id
            if on_still_confirmed:
                on_still_confirmed(confirmed_still_id)
        video = await self.upload_file(video_path, on_progress=_p2)
        self.uploaded_pairs.append((still_path.name, video_path.name, content_identifier))
        return UploadResult(
            remote_asset_id=confirmed_still_id,
            companion_remote_asset_id=video.remote_asset_id,
            verified=True,
            remote_size_bytes=combined_total,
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
        if not self._authenticated:
            raise AuthExpiredError(tr("msg.session_expired"))
        label = remote_asset_id + (":video" if live_video else "")
        self.download_calls.append((label, resume_offset))
        rule = self._maybe_trigger_fault(label)

        meta = self.remote_assets.get(remote_asset_id)
        if expected_fingerprint and meta:
            fingerprint = meta.live_video_checksum if live_video else meta.checksum
            if fingerprint != expected_fingerprint:
                raise PermanentAssetError("Original changed after scan")
        payload = (self.live_videos if live_video else self.remote_payloads).get(remote_asset_id)
        if payload is None:
            raise PermanentAssetError(f"Asset not found: {remote_asset_id}", http_status=404)

        total = len(payload)
        part_target_path.parent.mkdir(parents=True, exist_ok=True)
        mode = "ab" if resume_offset > 0 and part_target_path.exists() else "wb"
        written = resume_offset if mode == "ab" else 0
        remaining = payload[written:]

        # Simulate interrupted stream after partial_bytes to verify Range resume
        if rule and rule.error_type == "partial_download":
            cut = min(rule.partial_bytes, len(remaining))
            await self.bandwidth.wait_async(cut)
            with open(part_target_path, mode) as fh:
                fh.write(remaining[:cut])
            written += cut
            if on_progress:
                on_progress(written, total)
            raise TransientNetworkError("Connection reset mid-download", http_status=502)

        with open(part_target_path, mode) as fh:
            for offset in range(0, len(remaining), MOCK_CHUNK_SIZE):
                chunk = remaining[offset : offset + MOCK_CHUNK_SIZE]
                await self.bandwidth.wait_async(len(chunk))
                fh.write(chunk)
                written += len(chunk)
                if on_progress:
                    on_progress(written, total)
                if self.transfer_delay > 0:
                    await asyncio.sleep(self.transfer_delay)

        return written

    async def verify_asset(self, remote_asset_id: str) -> RemoteAsset | None:
        return self.remote_assets.get(remote_asset_id)

    async def health_check(self) -> bool:
        return self.healthy

"""Abstract CloudBackend protocol separating transfer engine from Apple protocols."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from lllarge.backends.bandwidth import BandwidthLimiter
from lllarge.models import AuthState, RemoteAsset, ServiceName

ProgressCallback = Callable[[int, int], None]  # (bytes_done, total_bytes)


@dataclass(slots=True)
class UploadResult:
    remote_asset_id: str
    verified: bool = True
    remote_checksum: str | None = None
    remote_size_bytes: int | None = None
    is_duplicate: bool = False
    companion_remote_asset_id: str | None = None


@dataclass(frozen=True, slots=True)
class UploadReceipt:
    """Registration is durable, but not proof that the original is available."""

    master_id: str
    asset_id: str
    reused_upload: bool = field(default=False, compare=False)


class ConfirmationDeferred(Exception):
    """The queue paused or entered a shared cooldown before the next read."""


@dataclass(slots=True)
class RequestOutcome:
    """Only bounded diagnostics. The effective status can differ from the HTTP response."""

    status: int | None = None
    retry_after: float = 0.0
    http_status: int | None = None
    response_status: int | None = None
    server_code: str | None = None
    header_after: float | None = None
    body_after: float | None = None
    service: str = ""
    starts: int = 0
    windows: tuple[int, int, int] = (0, 0, 0)
    start_gap_ms: int = 0
    gap_ms: int = 0
    pace_change: str = ""
    confirmed_bps: int = 0
    registration_hint: str = ""
    response_kind: str = ""
    response_bytes: int | None = None
    deferred: bool = False


RequestObserver = Callable[[str, float, RequestOutcome, float], None]


@runtime_checkable
class RegisteredUploadBackend(Protocol):
    """Optional two-stage upload for backends that return stable record IDs."""

    async def register_upload(
        self,
        source_path: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> UploadReceipt | UploadResult: ...

    async def confirm_upload(
        self,
        receipt: UploadReceipt,
        expected_size: int,
        *,
        can_poll: Callable[[], bool],
    ) -> UploadResult: ...


@runtime_checkable
class ManagedUploadBackend(RegisteredUploadBackend, Protocol):
    """An upload transport with per-stage controls shared across jobs."""

    def configure_requests(
        self,
        remaining: Callable[[], float],
        observe: RequestObserver,
    ) -> None: ...

    async def register_upload(
        self,
        source_path: Path,
        *,
        on_progress: ProgressCallback | None = None,
        can_send: Callable[[], bool] = lambda: True,
    ) -> UploadReceipt | UploadResult: ...


@runtime_checkable
class RegistrationCheckBackend(Protocol):
    """Bounded read-only recovery. Never walk the full library or submit a file."""

    async def check_registration(
        self,
        filename: str,
        size: int,
        sha256: str,
        *,
        can_poll: Callable[[], bool],
    ) -> str | None: ...


@runtime_checkable
class UploadProbeBackend(Protocol):
    """Coordinate an experimental sender increase with request pacing."""

    def upload_pace_since(self) -> float:
        """Monotonic start of the current pacing sample."""
        ...

    def begin_upload_probe(self, since: float, *, third: bool = False) -> bool:
        """Reserve the trial pace without accelerating service requests."""
        ...

    def end_upload_probe(self) -> None:
        """Release the reservation and collect fresh pacing samples."""
        ...


@runtime_checkable
class UploadFeedbackBackend(Protocol):
    """Transport that adjusts its request rate using completed upload components."""

    def record_confirmed_upload(self, size: int, started_at: float) -> None: ...


class CloudBackend(Protocol):
    service_name: ServiceName
    bandwidth: BandwidthLimiter

    async def get_auth_state(self, *, include_quota: bool = True) -> AuthState: ...

    async def login(self, apple_id: str, password: str, *, remember: bool = True) -> AuthState: ...

    async def resend_2fa_code(self) -> AuthState: ...

    async def submit_2fa_code(self, code: str) -> AuthState: ...

    async def logout(self) -> None: ...

    async def close(self) -> None: ...

    def iter_remote_assets(self) -> AsyncIterator[RemoteAsset]: ...

    async def catalog_cursor(self) -> str | None: ...

    async def catalog_unchanged(self, cursor: str) -> bool: ...

    async def hash_original(self, asset: RemoteAsset, *, live_video: bool = False) -> str:
        """Stream a single original for explicit content comparison, without a disk copy."""
        ...

    async def find_uploaded_file(self, filename: str, size: int, sha256: str) -> str | None:
        """Return a remote ID only after confirming original content, never by name alone."""
        ...

    async def upload_file(
        self,
        source_path: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult: ...

    async def upload_live_photo_pair(
        self,
        still_path: Path,
        video_path: Path,
        *,
        content_identifier: str | None = None,
        confirmed_still_id: str | None = None,
        on_still_confirmed: Callable[[str], None] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> UploadResult: ...

    async def download_asset(
        self,
        remote_asset_id: str,
        part_target_path: Path,
        *,
        resume_offset: int = 0,
        live_video: bool = False,
        expected_fingerprint: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> int: ...

    async def verify_asset(self, remote_asset_id: str) -> RemoteAsset | None: ...

    async def health_check(self) -> bool: ...

"""Domain models shared across DB, scanner, engine, backends, and FastAPI."""

from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import BaseModel, Field

Direction = Literal["upload", "download"]
ServiceName = Literal["icloud_photos", "icloud_drive", "mock"]
TwoFactorDelivery = Literal["trusted_device", "sms", "unknown", "mock"]
JobStatus = Literal[
    "draft",
    "scanning",
    "ready",
    "running",
    "paused",
    "paused_auth",
    "completed",
    "cancelled",
]
ItemKind = Literal[
    "file", "live_photo_pair", "live_photo_video", "motion_clip", "motion_still", "motion_movie"
]
ItemStatus = Literal[
    "discovered",
    "queued",
    "in_progress",
    "verifying",
    "retry_wait",
    "completed",
    "skipped",
    "failed",
]


class StorageQuota(BaseModel):
    total_bytes: int = 0
    used_bytes: int = 0
    available_bytes: int = 0
    over_quota: bool = False
    almost_full: bool = False


class AuthState(BaseModel):
    authenticated: bool = False
    remember: bool = True
    requires_2fa: bool = False
    two_factor_delivery: TwoFactorDelivery | None = None
    two_factor_retry_after: int = 0
    account_hint: str | None = None
    web_access_ok: bool | None = None
    session_expires_at: str | None = None
    quota: StorageQuota | None = None
    backend_name: str = "icloud_photos"

    @property
    def account_key(self) -> str | None:
        """Bind new plans to their account without copying the Apple ID into reports."""
        if not self.account_hint:
            return None
        return hashlib.sha256(self.account_hint.strip().casefold().encode()).hexdigest()


class RemoteAsset(BaseModel):
    remote_asset_id: str
    filename: str
    size_bytes: int
    checksum: str | None = None
    created_at: str | None = None
    media_type: str = "photo"  # photo | video | live_photo | file
    album: str | None = None
    is_live_photo: bool = False
    live_video_size_bytes: int | None = None
    live_video_checksum: str | None = None
    duration_seconds: int | None = None


class FileTotals(BaseModel):
    files: int = 0
    bytes: int = 0
    unknown_sizes: int = 0

    def add(self, other: FileTotals) -> None:
        self.files += other.files
        self.bytes += other.bytes
        self.unknown_sizes += other.unknown_sizes


class UploadBreakdown(BaseModel):
    # Physical files, including both parts of a paired Live Photo. The engine
    # still schedules (and audits) one item for the pair.
    scan_recorded: bool
    derived: FileTotals = Field(default_factory=FileTotals)
    source: FileTotals = Field(default_factory=FileTotals)
    excluded: FileTotals = Field(default_factory=FileTotals)
    reasons: dict[str, FileTotals] = Field(default_factory=dict)
    planned: FileTotals = Field(default_factory=FileTotals)
    completed: FileTotals = Field(default_factory=FileTotals)
    pending: FileTotals = Field(default_factory=FileTotals)
    failed: FileTotals = Field(default_factory=FileTotals)
    unconfirmed: FileTotals = Field(default_factory=FileTotals)

    def exclude(self, reason: str, totals: FileTotals) -> None:
        self.source.add(totals)
        self.excluded.add(totals)
        self.reasons.setdefault(reason, FileTotals()).add(totals)


class JobRecord(BaseModel):
    id: str
    direction: Direction
    service: ServiceName
    source_root: str
    target_root: str
    status: JobStatus
    config_json: str = "{}"
    created_at: str
    updated_at: str
    total_items: int = 0
    queued_items: int = 0
    completed_items: int = 0
    skipped_items: int = 0
    failed_items: int = 0
    total_bytes: int = 0
    transfer_bytes: int = 0
    transferred_bytes: int = 0
    queued_bytes: int = 0
    audit: dict[str, int] | None = None
    breakdown: UploadBreakdown | None = None


class ItemRecord(BaseModel):
    smart_json: str | None = Field(default=None, exclude=True)
    upload_uncertain: bool = False
    audit_status: Literal["verified", "missing", "different", "unknown"] | None = None
    pending_master_id: str | None = Field(default=None, exclude=True)
    pending_asset_id: str | None = Field(default=None, exclude=True)
    id: int
    job_id: str
    item_kind: ItemKind
    primary_path: str
    companion_path: str | None = None
    filename: str
    total_size_bytes: int
    sha256: str | None = None
    companion_sha256: str | None = None
    content_identifier: str | None = None
    captured_at: str | None = None
    status: ItemStatus
    skip_reason: str | None = None
    duplicate_of_path: str | None = None
    retry_count: int = 0
    next_retry_at: str | None = None
    remote_asset_id: str | None = None
    companion_remote_asset_id: str | None = None
    remote_fingerprint: str | None = None
    last_error_code: str | None = None
    last_error_user_message: str | None = None
    last_error_message: str | None = None
    updated_at: str


class AttemptRecord(BaseModel):
    id: int
    item_id: int
    attempt_no: int
    started_at: str
    finished_at: str | None = None
    http_status: int | None = None
    error_class: str | None = None
    bytes_transferred: int = 0
    detail: str | None = None


class DryRunSummary(BaseModel):
    smart_switch: dict | None = None
    job_id: str
    direction: Direction
    source_root: str
    target_root: str
    discovered_files: int
    discovered_bytes: int
    in_batch_duplicate_count: int = 0
    in_batch_duplicate_files: int = 0
    previous_duplicate_files: int = 0
    in_batch_duplicate_bytes: int = 0
    local_db_duplicate_count: int = 0
    local_db_duplicate_bytes: int = 0
    remote_duplicate_count: int = 0
    remote_duplicate_bytes: int = 0
    to_transfer_count: int
    to_transfer_bytes: int
    live_photo_pairs: int = 0
    live_pairs_to_transfer: int = 0
    unreadable_count: int = 0
    catalog_total: int | None = None
    catalog_missing_hashes: int = 0
    catalog_refreshed: bool = False
    unverified_upload_files: int = 0
    max_file_bytes: int = 0
    quota_available_bytes: int | None = None
    quota_sufficient: bool = True
    warnings: list[str] = Field(default_factory=list)


class PaginatedItems(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ItemRecord]

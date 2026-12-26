"""Tests for scanner, Live Photo pairing, 3-level dedup, quota, and Read-Only invariant."""

from __future__ import annotations

from pathlib import Path

from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.models import RemoteAsset
from lllarge.scanner.discovery import run_download_dry_run, run_upload_dry_run
from lllarge.scanner.metadata import compute_sha256_streaming


def test_upload_dry_run_3_level_dedup_live_photos_and_readonly(
    store: StateStore, sample_iphone_archive: Path
) -> None:
    # Snapshot all source files before Dry Run to assert 100% Read-Only guarantee
    before = {
        p: (p.stat().st_size, p.stat().st_mtime_ns, compute_sha256_streaming(p))
        for p in sample_iphone_archive.rglob("*")
        if p.is_file()
    }

    # Seed 1 existing JPG in remote_index to verify Level 3 dedup
    jpg_path = sample_iphone_archive / "Camera Roll" / "2024_03_10_09_15_IMG_0003.JPG"
    jpg_hash = compute_sha256_streaming(jpg_path)
    store.upsert_remote_assets(
        "icloud_photos",
        [
            RemoteAsset(
                remote_asset_id="rem-jpg",
                filename=jpg_path.name,
                size_bytes=jpg_path.stat().st_size,
                checksum=jpg_hash,
                created_at="2024-03-10T09:15:00Z",
            )
        ],
    )

    progress_steps: list[int] = []
    job, summary = run_upload_dry_run(
        store=store,
        sources=[sample_iphone_archive],
        service="icloud_photos",
        settings=UserSettings(live_photo_mode="pair"),
        quota_available_bytes=10 * 1024 * 1024,
        on_progress=lambda step, _lbl, _pct, _det: progress_steps.append(step),
    )

    # All 3 Dry Run steps emitted
    assert {1, 2, 3}.issubset(set(progress_steps))

    # System junk (Thumbs.db, .DS_Store) ignored: 8 real media files -> 6 units
    # (1 Live pair + 1 MOV + 1 JPG in Camera Roll; 1 dup Live pair in Live Photos;
    #  1 dup MOV in Videos; 1 unique HEIC in Portrait)
    assert summary.discovered_files == 8
    assert summary.in_batch_duplicate_count == 2  # Live Photos pair + Videos MOV
    assert summary.remote_duplicate_count == 1  # JPG already in iCloud
    assert summary.to_transfer_count == 3  # Live pair + big MOV + Portrait unique HEIC
    assert summary.live_photo_pairs == 1
    assert summary.quota_sufficient is True

    # Ensure unique file outside Camera Roll was NOT lost, and Camera Roll was kept canonical
    queued = store.list_items(job.id, tab="queue").items
    queued_names = {it.filename for it in queued}
    assert "2024_04_01_12_00_IMG_0004.HEIC" in queued_names
    assert "2024_02_20_14_30_IMG_0002.MOV" in queued_names
    live_item = next(it for it in queued if it.item_kind == "live_photo_pair")
    assert "Camera Roll" in live_item.primary_path
    assert live_item.companion_path is not None
    assert live_item.content_identifier == "12345678-1234-5678-1234-56789ABCDEF0"

    # Verify skip records point to the canonical Camera Roll file
    skips = store.list_items(job.id, tab="skips").items
    assert len(skips) == 3
    in_batch_skips = [s for s in skips if s.skip_reason == "in_batch_duplicate"]
    assert all(s.duplicate_of_path and "Camera Roll" in s.duplicate_of_path for s in in_batch_skips)

    # Strict Read-Only guarantee: zero files added/removed/modified in source tree!
    after = {
        p: (p.stat().st_size, p.stat().st_mtime_ns, compute_sha256_streaming(p))
        for p in sample_iphone_archive.rglob("*")
        if p.is_file()
    }
    assert before == after


def test_upload_dry_run_quota_insufficient_warning(
    store: StateStore, sample_iphone_archive: Path
) -> None:
    _, summary = run_upload_dry_run(
        store=store,
        sources=[sample_iphone_archive],
        service="icloud_photos",
        settings=UserSettings(),
        quota_available_bytes=1024,  # tiny quota
    )
    assert summary.quota_sufficient is False
    assert any("Недостаточно места в iCloud" in w for w in summary.warnings)


def test_download_dry_run_skips_existing_and_filters_selection(
    store: StateStore, tmp_path: Path
) -> None:
    store.upsert_remote_assets(
        "icloud_photos",
        [
            RemoteAsset(
                remote_asset_id="a1",
                filename="photo1.heic",
                size_bytes=100,
                created_at="2024-05-01T10:00:00Z",
                album="Vacation",
            ),
            RemoteAsset(
                remote_asset_id="a2",
                filename="video1.mov",
                size_bytes=500,
                created_at="2024-05-02T10:00:00Z",
                media_type="video",
                album="Vacation",
            ),
        ],
    )
    target = tmp_path / "downloads"
    target.mkdir()
    (target / "photo1.heic").write_bytes(b"x" * 100)  # already downloaded

    _, summary = run_download_dry_run(
        store=store,
        service="icloud_photos",
        target_dir=target,
        settings=UserSettings(),
        album="Vacation",
    )
    assert summary.discovered_files == 2
    assert summary.local_db_duplicate_count == 1
    assert summary.to_transfer_count == 1
    assert summary.to_transfer_bytes == 500
    assert summary.quota_sufficient is True


def test_single_file_upload_and_live_photo_modes(
    store: StateStore, sample_iphone_archive: Path
) -> None:
    # Single-file upload
    single = sample_iphone_archive / "Portrait" / "2024_04_01_12_00_IMG_0004.HEIC"
    _, s_single = run_upload_dry_run(
        store=store, sources=[single], service="mock", settings=UserSettings()
    )
    assert s_single.discovered_files == 1
    assert s_single.to_transfer_count == 1

    # live_photo_mode='still_only' omits companion .MOV
    cr = sample_iphone_archive / "Camera Roll"
    _, s_still = run_upload_dry_run(
        store=store,
        sources=[cr],
        service="mock",
        settings=UserSettings(live_photo_mode="still_only"),
    )
    assert s_still.live_photo_pairs == 0
    assert s_still.to_transfer_count == 3

    # live_photo_mode='separate' treats HEIC and MOV as independent files
    _, s_sep = run_upload_dry_run(
        store=store,
        sources=[cr],
        service="mock",
        settings=UserSettings(live_photo_mode="separate"),
    )
    assert s_sep.live_photo_pairs == 0
    assert s_sep.to_transfer_count == 4

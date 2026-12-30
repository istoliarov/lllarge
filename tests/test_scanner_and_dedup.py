"""Tests for scanner, Live Photo pairing, 3-level dedup, quota, and Read-Only invariant."""

from __future__ import annotations

import hashlib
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
                checksum=hashlib.sha256(b"x" * 100).hexdigest(),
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


def test_same_stem_keeps_every_original_and_checks_video_hash(
    store: StateStore, tmp_path: Path
) -> None:
    src = tmp_path / "source"
    src.mkdir()
    for ext in ("jpg", "heic", "mov"):
        (src / f"photo.{ext}").write_bytes(ext.encode())
    job, summary = run_upload_dry_run(
        store=store, sources=[src], service="mock", settings=UserSettings()
    )
    assert summary.discovered_files == 3
    assert summary.to_transfer_count == 2
    items = store.list_items(job.id).items
    pair = next(it for it in items if it.item_kind == "live_photo_pair")
    assert pair.filename == "photo.heic"
    assert {i.filename for i in items} == {"photo.jpg", "photo.heic"}
    store.update_item_status(pair.id, "completed", remote_asset_id="old")
    (src / "photo.mov").write_bytes(b"another video")
    store.upsert_remote_assets(
        "mock",
        [
            RemoteAsset(
                remote_asset_id="still", filename=pair.filename, size_bytes=4, checksum=pair.sha256
            ),
            RemoteAsset(
                remote_asset_id="other", filename="photo.jpg", size_bytes=3, checksum="0" * 64
            ),
        ],
    )
    _, again = run_upload_dry_run(
        store=store, sources=[src], service="mock", settings=UserSettings()
    )
    assert again.to_transfer_count == 2
    assert again.live_photo_pairs == 1


def test_unreadable_file_goes_to_quarantine_without_blocking_scan(
    store: StateStore, tmp_path: Path, monkeypatch
):
    from lllarge.scanner import discovery

    (tmp_path / "bad.jpg").write_bytes(b"bad")
    (tmp_path / "good.jpg").write_bytes(b"good")

    def selective_hash(path):
        if path.name == "bad.jpg":
            raise PermissionError("test read failure")
        return compute_sha256_streaming(path)

    monkeypatch.setattr(discovery, "compute_sha256_streaming", selective_hash)
    job, result = run_upload_dry_run(
        store=store, sources=[tmp_path], service="mock", settings=UserSettings()
    )
    assert result.warnings and result.to_transfer_count == 1
    assert job.failed_items == 1
    assert store.list_items(job.id, tab="quarantine").items[0].filename == "bad.jpg"


def test_live_identifier_wins_over_matching_filename(store: StateStore, tmp_path: Path):
    cid = b"12345678-1234-5678-1234-56789ABCDEF0"
    other = b"99999999-1234-5678-1234-56789ABCDEF0"
    (tmp_path / "one.heic").write_bytes(b"ContentIdentifier:" + cid)
    (tmp_path / "one.mov").write_bytes(b"content.identifier:" + other)
    (tmp_path / "renamed.mov").write_bytes(b"content.identifier:" + cid)
    (tmp_path / "extra.jpg").write_bytes(b"standalone")
    (tmp_path / "extra.mov").write_bytes(b"unrelated")
    job, _ = run_upload_dry_run(
        store=store, sources=[tmp_path], service="mock", settings=UserSettings()
    )
    items = {item.filename: item for item in store.list_items(job.id).items}
    assert Path(items["one.heic"].companion_path).name == "renamed.mov"
    assert items["one.mov"].item_kind == "file"
    stills, _ = run_upload_dry_run(
        store=store,
        sources=[tmp_path],
        service="mock",
        settings=UserSettings(live_photo_mode="still_only"),
    )
    assert {i.filename for i in store.list_items(stills.id).items} == {
        "one.heic",
        "one.mov",
        "extra.jpg",
        "extra.mov",
    }


def test_upload_warns_about_unknown_hashes_and_never_skips_by_name(store, tmp_path):
    source = tmp_path / "unknown.jpg"
    source.write_bytes(b"unique")

    def analyze():
        return run_upload_dry_run(
            store=store, service="mock", sources=[source], settings=UserSettings()
        )[1]

    assert any("Каталог iCloud пуст" in warning for warning in analyze().warnings)
    asset = RemoteAsset(
        remote_asset_id="asset",
        filename=source.name,
        size_bytes=source.stat().st_size,
        checksum="opaque",
    )
    store.upsert_remote_assets("mock", [asset])
    result = analyze()
    assert result.to_transfer_count == 1
    assert any("Возможны повторы" in warning for warning in result.warnings)
    asset.checksum = compute_sha256_streaming(source).upper()
    store.upsert_remote_assets("mock", [asset])
    assert analyze().remote_duplicate_count == 1

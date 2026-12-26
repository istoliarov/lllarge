"""Streaming folder/file discovery, Live Photo pairing, and 3-level deduplication Dry Run."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.models import DryRunSummary, JobRecord, ServiceName
from lllarge.platform.paths import (
    get_free_disk_bytes,
    is_system_junk,
    normalize_filename,
    normalize_path_key,
    to_os_path,
)
from lllarge.scanner.metadata import compute_sha256_streaming, extract_media_metadata

IMAGE_LIVE_EXTS = frozenset({".heic", ".heif", ".jpg", ".jpeg"})
VIDEO_LIVE_EXTS = frozenset({".mov"})

DryRunProgressCallback = Callable[[int, str, float, str], None]
# (step_number 1..3, step_label, percent 0..100, detail_text)


@dataclass(slots=True)
class _CandidateUnit:
    item_kind: str  # 'file' | 'live_photo_pair'
    primary_path: Path
    companion_path: Path | None
    filename: str
    primary_size: int
    companion_size: int
    total_size: int
    primary_mtime_ns: int
    companion_mtime_ns: int | None
    captured_at: str | None = None
    content_identifier: str | None = None
    sha256: str | None = None
    companion_sha256: str | None = None


def _iter_source_files(
    sources: list[Path],
    *,
    allowed_extensions: set[str],
    ignore_system_files: bool,
) -> list[Path]:
    """Deterministically collect eligible files from folder(s) or individual file paths."""
    collected: list[Path] = []
    for src in sources:
        os_src = to_os_path(src)
        if not os_src.exists():
            continue
        if os_src.is_file():
            if ignore_system_files and is_system_junk(src):
                continue
            if allowed_extensions and src.suffix.lower() not in allowed_extensions:
                continue
            collected.append(src.resolve())
        elif os_src.is_dir():
            for dirpath, dirnames, filenames in os.walk(os_src):
                dirnames.sort(key=str.lower)
                filenames.sort(key=str.lower)
                for fn in filenames:
                    fp = Path(dirpath) / fn
                    if ignore_system_files and is_system_junk(fp):
                        continue
                    if allowed_extensions and fp.suffix.lower() not in allowed_extensions:
                        continue
                    collected.append(fp.resolve())
    return collected


def _group_live_photos(files: list[Path], live_photo_mode: str) -> list[_CandidateUnit]:
    """Group matching still + .mov Live Photo pairs in the same directory."""
    if live_photo_mode == "separate":
        units: list[_CandidateUnit] = []
        for fp in files:
            st = to_os_path(fp).stat()
            units.append(
                _CandidateUnit(
                    item_kind="file",
                    primary_path=fp,
                    companion_path=None,
                    filename=normalize_filename(fp.name),
                    primary_size=st.st_size,
                    companion_size=0,
                    total_size=st.st_size,
                    primary_mtime_ns=st.st_mtime_ns,
                    companion_mtime_ns=None,
                )
            )
        return units

    by_dir_stem: dict[tuple[str, str], dict[str, Path]] = {}
    ordered_keys: list[tuple[str, str]] = []
    standalone: list[Path] = []

    for fp in files:
        ext = fp.suffix.lower()
        if ext in IMAGE_LIVE_EXTS or ext in VIDEO_LIVE_EXTS:
            key = (normalize_path_key(fp.parent), normalize_filename(fp.stem).upper())
            if key not in by_dir_stem:
                by_dir_stem[key] = {}
                ordered_keys.append(key)
            # Prefer HEIC over JPG if both somehow exist
            if ext in IMAGE_LIVE_EXTS:
                if "still" not in by_dir_stem[key] or ext in {".heic", ".heif"}:
                    by_dir_stem[key]["still"] = fp
            else:
                by_dir_stem[key]["mov"] = fp
        else:
            standalone.append(fp)

    units = []
    for key in ordered_keys:
        bucket = by_dir_stem[key]
        still = bucket.get("still")
        mov = bucket.get("mov")
        if still and mov:
            s_st = to_os_path(still).stat()
            m_st = to_os_path(mov).stat()
            if live_photo_mode == "still_only":
                units.append(
                    _CandidateUnit(
                        item_kind="file",
                        primary_path=still,
                        companion_path=None,
                        filename=normalize_filename(still.name),
                        primary_size=s_st.st_size,
                        companion_size=0,
                        total_size=s_st.st_size,
                        primary_mtime_ns=s_st.st_mtime_ns,
                        companion_mtime_ns=None,
                    )
                )
            else:
                units.append(
                    _CandidateUnit(
                        item_kind="live_photo_pair",
                        primary_path=still,
                        companion_path=mov,
                        filename=normalize_filename(still.name),
                        primary_size=s_st.st_size,
                        companion_size=m_st.st_size,
                        total_size=s_st.st_size + m_st.st_size,
                        primary_mtime_ns=s_st.st_mtime_ns,
                        companion_mtime_ns=m_st.st_mtime_ns,
                    )
                )
        else:
            fp = still or mov
            assert fp is not None
            st = to_os_path(fp).stat()
            units.append(
                _CandidateUnit(
                    item_kind="file",
                    primary_path=fp,
                    companion_path=None,
                    filename=normalize_filename(fp.name),
                    primary_size=st.st_size,
                    companion_size=0,
                    total_size=st.st_size,
                    primary_mtime_ns=st.st_mtime_ns,
                    companion_mtime_ns=None,
                )
            )

    for fp in standalone:
        st = to_os_path(fp).stat()
        units.append(
            _CandidateUnit(
                item_kind="file",
                primary_path=fp,
                companion_path=None,
                filename=normalize_filename(fp.name),
                primary_size=st.st_size,
                companion_size=0,
                total_size=st.st_size,
                primary_mtime_ns=st.st_mtime_ns,
                companion_mtime_ns=None,
            )
        )

    # Prefer Camera Roll items first so cross-folder duplicates keep Camera Roll as canonical
    def _sort_key(u: _CandidateUnit) -> tuple[int, str]:
        p = str(u.primary_path).lower()
        prio = 0 if "camera roll" in p else 1
        return (prio, p)

    units.sort(key=_sort_key)
    return units


def _get_or_compute_hash(store: StateStore, path: Path, size: int, mtime_ns: int) -> str:
    key = normalize_path_key(path)
    cached = store.get_cached_hash(key, size, mtime_ns)
    if cached:
        return cached
    digest = compute_sha256_streaming(path)
    store.put_cached_hash(key, size, mtime_ns, digest)
    return digest


def run_upload_dry_run(
    *,
    store: StateStore,
    sources: list[Path],
    service: ServiceName,
    settings: UserSettings,
    quota_available_bytes: int | None = None,
    check_remote: bool = True,
    on_progress: DryRunProgressCallback | None = None,
) -> tuple[JobRecord, DryRunSummary]:
    """
    Execute 3-step Upload Dry Run:
      1. Streaming scan & Live Photo pairing
      2. Level 1 (in-batch) + Level 2 (local SQLite) content deduplication
      3. Level 3 (remote iCloud index) deduplication + iCloud quota check
    Strictly read-only against source files.
    """
    source_label = str(sources[0]) if len(sources) == 1 else f"{len(sources)} selected paths"
    job = store.create_job(
        direction="upload",
        service=service,
        source_root=source_label,
        target_root=service,
        status="scanning",
        config=settings.model_dump(),
    )

    # --- Step 1: Scan & Pair ---
    if on_progress:
        on_progress(1, "Сканирование папки", 10.0, f"Обход {source_label}…")

    allowed = {ext.lower() for ext in settings.allowed_extensions}
    raw_files = _iter_source_files(
        sources,
        allowed_extensions=allowed,
        ignore_system_files=settings.ignore_system_files,
    )
    units = _group_live_photos(raw_files, settings.live_photo_mode)

    discovered_files = len(raw_files)
    discovered_bytes = sum(u.total_size for u in units)
    max_file_bytes = max(
        (max(u.primary_size, u.companion_size) for u in units),
        default=0,
    )

    if on_progress:
        on_progress(
            1,
            "Сканирование папки",
            100.0,
            f"Найдено {discovered_files} файлов ({len(units)} элементов)",
        )

    # --- Step 2: Hash & Deduplicate (In-Batch + Local DB) ---
    if on_progress:
        on_progress(2, "Поиск локальных дублей", 5.0, "Вычисление потоковых SHA-256…")

    seen_in_batch: dict[tuple[str, str | None], str] = {}
    items_to_insert: list[dict[str, Any]] = []

    in_batch_dup_count = 0
    in_batch_dup_bytes = 0
    local_db_dup_count = 0
    local_db_dup_bytes = 0
    remote_dup_count = 0
    remote_dup_bytes = 0
    to_transfer_count = 0
    to_transfer_bytes = 0
    live_pairs_to_transfer = 0

    total_units = max(len(units), 1)
    for idx, u in enumerate(units, start=1):
        # Extract metadata (read-only 128 KB peek)
        p_meta = extract_media_metadata(u.primary_path)
        u.captured_at = p_meta.captured_at
        u.content_identifier = p_meta.content_identifier
        if u.companion_path is not None:
            c_meta = extract_media_metadata(u.companion_path)
            if not u.content_identifier and c_meta.content_identifier:
                u.content_identifier = c_meta.content_identifier

        # Compute streaming SHA-256 (cached by path + size + mtime_ns)
        u.sha256 = _get_or_compute_hash(store, u.primary_path, u.primary_size, u.primary_mtime_ns)
        if u.companion_path is not None and u.companion_mtime_ns is not None:
            u.companion_sha256 = _get_or_compute_hash(
                store, u.companion_path, u.companion_size, u.companion_mtime_ns
            )

        if on_progress and (idx % 25 == 0 or idx == len(units)):
            pct = round(idx * 100.0 / total_units, 1)
            on_progress(2, "Поиск локальных дублей", pct, f"Проверено {idx} / {len(units)}")

        batch_key = (u.sha256, u.companion_sha256)
        status = "queued"
        skip_reason: str | None = None
        dup_of: str | None = None
        remote_id: str | None = None

        # Level 1: In-batch duplicate (e.g. Camera Roll vs Videos/Live Photos)
        if batch_key in seen_in_batch:
            status = "skipped"
            skip_reason = "in_batch_duplicate"
            dup_of = seen_in_batch[batch_key]
            in_batch_dup_count += 1
            in_batch_dup_bytes += u.total_size
        else:
            seen_in_batch[batch_key] = str(u.primary_path)

            # Level 2: Previously completed in local SQLite
            prev_path = store.has_completed_sha256(u.sha256, service=service)
            if prev_path:
                status = "skipped"
                skip_reason = "already_uploaded_local"
                dup_of = prev_path
                local_db_dup_count += 1
                local_db_dup_bytes += u.total_size
            elif check_remote:
                # Level 3: Existing asset in cached remote iCloud index
                rmatch = store.find_remote_match(
                    service,
                    filename=u.filename,
                    size_bytes=u.primary_size,
                    checksum=u.sha256,
                    captured_at=u.captured_at,
                )
                if rmatch:
                    status = "skipped"
                    skip_reason = "already_in_icloud"
                    dup_of = f"iCloud:{rmatch.filename} ({rmatch.created_at or 'ok'})"
                    remote_id = rmatch.remote_asset_id
                    remote_dup_count += 1
                    remote_dup_bytes += u.total_size

        if status == "queued":
            to_transfer_count += 1
            to_transfer_bytes += u.total_size
            if u.item_kind == "live_photo_pair":
                live_pairs_to_transfer += 1

        items_to_insert.append(
            {
                "job_id": job.id,
                "item_kind": u.item_kind,
                "primary_path": str(u.primary_path),
                "companion_path": str(u.companion_path) if u.companion_path else None,
                "filename": u.filename,
                "total_size_bytes": u.total_size,
                "sha256": u.sha256,
                "companion_sha256": u.companion_sha256,
                "content_identifier": u.content_identifier,
                "captured_at": u.captured_at,
                "status": status,
                "skip_reason": skip_reason,
                "duplicate_of_path": dup_of,
                "remote_asset_id": remote_id,
            }
        )

    # --- Step 3: Persist & Quota Check ---
    if on_progress:
        on_progress(3, "Сверка с iCloud Photos", 50.0, "Сохранение очереди и проверка квоты…")

    store.add_items_bulk(items_to_insert)
    store.update_job_status(job.id, "ready")

    warnings: list[str] = []
    quota_sufficient = True
    if quota_available_bytes is not None and to_transfer_bytes > quota_available_bytes:
        quota_sufficient = False
        warnings.append(
            f"Недостаточно места в iCloud: требуется {to_transfer_bytes / (1024**3):.2f} ГБ, "
            f"свободно {quota_available_bytes / (1024**3):.2f} ГБ."
        )

    if on_progress:
        on_progress(3, "Сверка с iCloud Photos", 100.0, "Анализ завершён")

    refreshed_job = store.get_job(job.id)
    assert refreshed_job is not None
    summary = DryRunSummary(
        job_id=job.id,
        direction="upload",
        source_root=source_label,
        target_root=service,
        discovered_files=discovered_files,
        discovered_bytes=discovered_bytes,
        in_batch_duplicate_count=in_batch_dup_count,
        in_batch_duplicate_bytes=in_batch_dup_bytes,
        local_db_duplicate_count=local_db_dup_count,
        local_db_duplicate_bytes=local_db_dup_bytes,
        remote_duplicate_count=remote_dup_count,
        remote_duplicate_bytes=remote_dup_bytes,
        to_transfer_count=to_transfer_count,
        to_transfer_bytes=to_transfer_bytes,
        live_photo_pairs=live_pairs_to_transfer,
        max_file_bytes=max_file_bytes,
        quota_available_bytes=quota_available_bytes,
        quota_sufficient=quota_sufficient,
        warnings=warnings,
    )
    return refreshed_job, summary


def run_download_dry_run(
    *,
    store: StateStore,
    service: ServiceName,
    target_dir: Path,
    settings: UserSettings,
    remote_asset_ids: list[str] | None = None,
    album: str | None = None,
    year: str | None = None,
    media_type: str | None = None,
) -> tuple[JobRecord, DryRunSummary]:
    """Plan bulk or single-file download from iCloud into target_dir with disk free-space check."""
    resolved_target = target_dir.resolve()
    scope_desc = (
        f"{len(remote_asset_ids)} selected"
        if remote_asset_ids
        else album or year or media_type or "All Photos"
    )
    job = store.create_job(
        direction="download",
        service=service,
        source_root=f"{service}:{scope_desc}",
        target_root=str(resolved_target),
        status="scanning",
        config=settings.model_dump(),
    )

    _, all_assets = store.browse_remote_index(
        service,
        album=album,
        year=year,
        media_type=media_type,
        limit=1_000_000,
        offset=0,
    )
    if remote_asset_ids is not None:
        wanted = set(remote_asset_ids)
        selected = [a for a in all_assets if a.remote_asset_id in wanted]
    else:
        selected = all_assets

    items_to_insert: list[dict[str, Any]] = []
    local_dup_count = 0
    local_dup_bytes = 0
    to_transfer_count = 0
    to_transfer_bytes = 0
    max_file_bytes = 0

    for asset in selected:
        dest_file = resolved_target / normalize_filename(asset.filename)
        max_file_bytes = max(max_file_bytes, asset.size_bytes)
        if dest_file.exists() and dest_file.stat().st_size == asset.size_bytes:
            status = "skipped"
            skip_reason = "already_exists_local"
            dup_of = str(dest_file)
            local_dup_count += 1
            local_dup_bytes += asset.size_bytes
        else:
            status = "queued"
            skip_reason = None
            dup_of = None
            to_transfer_count += 1
            to_transfer_bytes += asset.size_bytes

        items_to_insert.append(
            {
                "job_id": job.id,
                "item_kind": "file",
                "primary_path": str(dest_file),
                "companion_path": None,
                "filename": normalize_filename(asset.filename),
                "total_size_bytes": asset.size_bytes,
                "sha256": asset.checksum,
                "captured_at": asset.created_at,
                "status": status,
                "skip_reason": skip_reason,
                "duplicate_of_path": dup_of,
                "remote_asset_id": asset.remote_asset_id,
            }
        )

    store.add_items_bulk(items_to_insert)
    store.update_job_status(job.id, "ready")

    free_disk = get_free_disk_bytes(resolved_target)
    warnings: list[str] = []
    quota_sufficient = free_disk >= to_transfer_bytes
    if not quota_sufficient:
        warnings.append(
            f"Недостаточно места на диске {resolved_target}: нужно "
            f"{to_transfer_bytes / (1024**3):.2f} ГБ, свободно {free_disk / (1024**3):.2f} ГБ."
        )

    refreshed_job = store.get_job(job.id)
    assert refreshed_job is not None
    summary = DryRunSummary(
        job_id=job.id,
        direction="download",
        source_root=job.source_root,
        target_root=str(resolved_target),
        discovered_files=len(selected),
        discovered_bytes=sum(a.size_bytes for a in selected),
        local_db_duplicate_count=local_dup_count,
        local_db_duplicate_bytes=local_dup_bytes,
        to_transfer_count=to_transfer_count,
        to_transfer_bytes=to_transfer_bytes,
        max_file_bytes=max_file_bytes,
        quota_available_bytes=free_disk,
        quota_sufficient=quota_sufficient,
        warnings=warnings,
    )
    return refreshed_job, summary

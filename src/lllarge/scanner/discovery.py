"""Streaming folder/file discovery, Live Photo pairing, and 3-level deduplication Dry Run."""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.errors import format_error
from lllarge.i18n import tr
from lllarge.models import DryRunSummary, JobRecord, RemoteAsset, ServiceName
from lllarge.platform.paths import (
    download_filename,
    get_free_disk_bytes,
    is_system_junk,
    normalize_filename,
    normalize_path_key,
    to_os_path,
)
from lllarge.scanner.catalog import UploadCatalog
from lllarge.scanner.live_conversion import LivePhotoError
from lllarge.scanner.metadata import compute_sha256_streaming, extract_media_metadata
from lllarge.scanner.motion_upload import PairFingerprint, fingerprint
from lllarge.scanner.smart_plan import (
    checked_source,
    collect_details,
    plan_summary,
    reconcile_dates,
    save_plan,
    span_digest,
)
from lllarge.scanner.smart_switch import SmartScan, scan_smart_switch

IMAGE_LIVE_EXTS = frozenset({".heic", ".heif", ".jpg", ".jpeg"})
VIDEO_LIVE_EXTS = frozenset({".mov"})

DryRunProgressCallback = Callable[[int, str, float, str], None]
# (step_number 1..3, step_label, percent 0..100, detail_text)


@dataclass(slots=True)
class _CandidateUnit:
    item_kind: str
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
    smart: dict | None = None


@dataclass(slots=True)
class UploadSelection:
    files: list[Path] = field(default_factory=list)
    smart: SmartScan | None = None
    options: dict = field(default_factory=dict)
    exclusions: dict[Path, tuple[str, int | None]] = field(default_factory=dict)
    converted: dict[Path, PairFingerprint] = field(default_factory=dict)
    conversion_errors: set[Path] = field(default_factory=set)

    def exclude(self, path: Path, reason: str) -> None:
        # Never open filtered files. A missing size doesn't make them eligible
        # for transfer and must not silently turn into a zero-byte file.
        try:
            size = to_os_path(path).stat().st_size
        except OSError:
            size = None
        self.exclusions[path] = (reason, size)


def _scan_selection(
    sources: list[Path], settings: UserSettings, smart_options: dict | None = None
) -> UploadSelection:
    options = {
        **(smart_options or {}),
        "allowed_extensions": settings.allowed_extensions,
        "ignore_system_files": settings.ignore_system_files,
    }
    scan = scan_smart_switch(sources, options, inspect_media=True)
    if options.get("backup_ids") is not None and (
        not scan.backups or not set(options["backup_ids"]) <= {b["id"] for b in scan.backups}
    ):
        raise ValueError(tr("msg.smart_changed"))
    selection = UploadSelection(smart=scan if scan.backups else None, options=options)
    allowed = {ext.lower() for ext in settings.allowed_extensions}
    accepted: set[Path] = set()

    def visit(path: Path) -> None:
        if settings.ignore_system_files and is_system_junk(path):
            selection.exclude(path.absolute(), "system_file")
        elif allowed and path.suffix.lower() not in allowed:
            selection.exclude(path.absolute(), "excluded_format")
        else:
            # Overlapping selections must not enqueue or account for a file twice.
            resolved = path.resolve()
            if resolved not in accepted:
                accepted.add(resolved)
                selection.files.append(resolved)

    def raise_scan_error(exc: OSError) -> None:
        raise exc

    if scan.backups:
        selection.exclusions.update(scan.exclusions)
        for info in scan.files:
            # Smart Switch enumerates only eligible, non-reparse files. Preserve the
            # same path spelling as the manifest matcher, including long Windows paths.
            if info.path not in accepted:
                accepted.add(info.path)
                selection.files.append(info.path)
                if options.get("motion") == "pair" and info.motion:
                    try:
                        selection.converted[info.path] = fingerprint(info)
                    except LivePhotoError:
                        info.warnings.append("live_unsupported")
                    except OSError:
                        selection.conversion_errors.add(info.path)
    for src in scan.ordinary:
        os_src = to_os_path(src)
        if not os_src.exists():
            raise FileNotFoundError(str(src))
        if os_src.is_file():
            visit(src)
        elif os_src.is_dir():
            for dirpath, dirnames, filenames in os.walk(os_src, onerror=raise_scan_error):
                dirnames.sort(key=str.lower)
                for name in sorted(filenames, key=str.lower):
                    visit(Path(dirpath) / name)
    return selection


def collect_upload_files(sources: list[Path], settings: UserSettings) -> list[Path]:
    return _scan_selection(sources, settings).files


def prepare_catalog(
    sources: list[Path],
    settings: UserSettings,
    smart_options: dict | None = None,
) -> tuple[UploadSelection, UploadCatalog]:
    selection = _scan_selection(sources, settings, smart_options)
    sizes = {to_os_path(path).stat().st_size for path in selection.files}
    for pair in selection.converted.values():
        sizes.update((pair.still.size, pair.movie.size))
    if selection.smart and selection.options.get("motion") == "clip":
        selected = set(selection.files)
        sizes.update(f.motion[1] for f in selection.smart.files if f.motion and f.path in selected)
    return selection, UploadCatalog(sizes)


def _group_live_photos(selection: UploadSelection, live_photo_mode: str) -> list[_CandidateUnit]:
    """Within a directory, match explicit Apple identifiers before filename stems."""
    smart = selection.smart
    details = collect_details(smart, selection.options, set(selection.files)) if smart else {}
    files = [p for p in selection.files if p not in details]
    metadata = [extract_media_metadata(path) for path in files]
    pairs: dict[int, int] = {}
    paired_movies: set[int] = set()
    if live_photo_mode != "separate":
        by_id: dict[tuple[Path, str], list[int]] = {}
        by_stem: dict[tuple[Path, str], list[int]] = {}
        stills: list[int] = []
        for i, path in enumerate(files):
            ext = path.suffix.lower()
            if ext in IMAGE_LIVE_EXTS:
                stills.append(i)
            elif ext in VIDEO_LIVE_EXTS:
                if cid := metadata[i].content_identifier:
                    by_id.setdefault((path.parent, cid), []).append(i)
                stem = normalize_filename(path.stem).casefold()
                by_stem.setdefault((path.parent, stem), []).append(i)

        stills.sort(key=lambda i: files[i].suffix.lower() not in {".heic", ".heif"})
        for explicit in (True, False):
            for i in stills:
                if i in pairs:
                    continue
                path, cid = files[i], metadata[i].content_identifier
                if explicit:
                    candidates = by_id.get((path.parent, cid), []) if cid else []
                else:
                    stem = normalize_filename(path.stem).casefold()
                    candidates = by_stem.get((path.parent, stem), [])
                for j in candidates:
                    movie = metadata[j]
                    if j in paired_movies:
                        continue
                    if cid and movie.content_identifier and movie.content_identifier != cid:
                        continue
                    # Never omit an unrelated movie solely because its name matches.
                    if (
                        live_photo_mode == "still_only"
                        and not explicit
                        and not movie.has_still_image_time
                    ):
                        continue
                    pairs[i] = j
                    paired_movies.add(j)
                    break

    units: list[_CandidateUnit] = []
    if smart:
        for f in smart.files:
            info = details.get(f.path)
            if info is None:
                continue
            if f.motion and selection.options.get("motion") == "clip":
                info["clip"] = list(f.motion)
            units.append(
                _CandidateUnit(
                    item_kind="file",
                    primary_path=f.path,
                    companion_path=None,
                    filename=normalize_filename(f.path.name),
                    primary_size=f.size,
                    companion_size=0,
                    total_size=f.size,
                    primary_mtime_ns=f.mtime_ns,
                    companion_mtime_ns=None,
                    captured_at=info["captured_at"],
                    smart=info,
                )
            )
    for i, path in enumerate(files):
        if i in paired_movies:
            if live_photo_mode == "still_only":
                selection.exclude(path, "still_only")
            continue
        video = pairs.get(i) if live_photo_mode == "pair" else None
        companion = files[video] if video is not None else None
        info = to_os_path(path).stat()
        other = to_os_path(companion).stat() if companion else None
        size = other.st_size if other else 0
        cid = metadata[i].content_identifier
        if not cid and video is not None:
            cid = metadata[video].content_identifier
        units.append(
            _CandidateUnit(
                item_kind="live_photo_pair" if companion else "file",
                primary_path=path,
                companion_path=companion,
                filename=normalize_filename(path.name),
                primary_size=info.st_size,
                companion_size=size,
                total_size=info.st_size + size,
                primary_mtime_ns=info.st_mtime_ns,
                companion_mtime_ns=other.st_mtime_ns if other else None,
                content_identifier=cid,
                captured_at=metadata[i].captured_at,
            )
        )

    if live_photo_mode != "separate":

        def sort_key(unit: _CandidateUnit) -> tuple[bool, str]:
            path = str(unit.primary_path).lower()
            return "camera roll" not in path, path

        units.sort(key=sort_key)
    return units


def _motion_units(unit: _CandidateUnit, pair: PairFingerprint) -> Iterator[_CandidateUnit]:
    assert unit.smart
    for kind, part in (("motion_still", pair.still), ("motion_movie", pair.movie)):
        info = dict(unit.smart, source_sha256=pair.source_sha256, video=kind == "motion_movie")
        info["warnings"] = list(info["warnings"])
        if pair.inferred:
            info["warnings"].append("live_inferred")
        yield replace(
            unit,
            item_kind=kind,
            filename=normalize_filename(unit.primary_path.stem + part.suffix),
            primary_size=part.size,
            total_size=part.size,
            sha256=part.sha256,
            content_identifier=pair.identifier,
            smart=info,
        )


def _get_or_compute_hash(
    store: StateStore, path: Path, size: int, mtime_ns: int, *, refresh: bool = False
) -> str:
    key = normalize_path_key(path)
    cached = store.get_cached_hash(key, size, mtime_ns)
    if cached and not refresh:
        return cached
    digest = compute_sha256_streaming(path)
    current = to_os_path(path).stat()
    if (current.st_size, current.st_mtime_ns) != (size, mtime_ns):
        raise OSError("Source changed during scan")
    if digest != cached:
        store.put_cached_hash(key, size, mtime_ns, digest)
    return digest


def _deduplicate_units(
    units: list[_CandidateUnit],
    catalog: UploadCatalog | None = None,
) -> Iterator[tuple[_CandidateUnit, str | None]]:
    """Keep intact pairs first, then emit each remaining distinct component once."""
    # Digest -> (first path, paired video digest if this is a paired still).
    seen: dict[str, tuple[str, str | None]] = {}
    for unit in sorted(units, key=lambda u: u.companion_path is None):
        still, movie = unit.sha256, unit.companion_sha256
        assert still
        first = seen.get(still)
        if not movie or (first and first[1] == movie):
            seen.setdefault(still, (str(unit.primary_path), None))
            yield unit, first[0] if first else None
            continue
        assert unit.companion_path is not None
        split_remote = catalog is not None and (
            ((unit.primary_size, still) in catalog.matches)
            != ((unit.companion_size, movie) in catalog.matches)
        )
        if not first and movie not in seen and movie != still and not split_remote:
            seen[still] = (str(unit.primary_path), movie)
            seen[movie] = (str(unit.companion_path), None)
            yield unit, None
            continue
        # A partial overlap must neither duplicate the shared bytes nor lose the other file.
        for path, digest, size, stamp in (
            (unit.primary_path, still, unit.primary_size, unit.primary_mtime_ns),
            (unit.companion_path, movie, unit.companion_size, unit.companion_mtime_ns),
        ):
            assert stamp is not None
            previous = seen.get(digest)
            seen.setdefault(digest, (str(path), None))
            yield (
                _CandidateUnit(
                    item_kind="file",
                    primary_path=path,
                    companion_path=None,
                    filename=normalize_filename(path.name),
                    primary_size=size,
                    companion_size=0,
                    total_size=size,
                    primary_mtime_ns=stamp,
                    companion_mtime_ns=None,
                    captured_at=unit.captured_at,
                    sha256=digest,
                ),
                previous[0] if previous else None,
            )


def run_upload_dry_run(
    *,
    store: StateStore,
    sources: list[Path],
    service: ServiceName,
    settings: UserSettings,
    quota_available_bytes: int | None = None,
    prepared: tuple[UploadSelection, UploadCatalog] | None = None,
    check_remote: bool = True,
    preview: bool = False,
    account_key: str | None = None,
    on_progress: DryRunProgressCallback | None = None,
    smart_options: dict | None = None,
    smart_capabilities: dict | None = None,
) -> tuple[JobRecord, DryRunSummary]:
    """
    Execute 3-step Upload Dry Run:
      1. Streaming scan & Live Photo pairing
      2. Level 1 (in-batch) + Level 2 (local SQLite) content deduplication
      3. Level 3 (remote iCloud index) deduplication + iCloud quota check
    Strictly read-only against source files.
    """
    source_label = str(sources[0]) if len(sources) == 1 else f"{len(sources)} selected paths"
    # --- Step 1: Scan & Pair ---
    if on_progress:
        on_progress(1, tr("scan.folder"), 10.0, tr("scan.scanning", source_label))

    selection, catalog = prepared or (_scan_selection(sources, settings, smart_options), None)
    units = _group_live_photos(selection, settings.live_photo_mode)
    job = store.create_job(
        direction="upload",
        service=service,
        source_root=source_label,
        target_root=service,
        status="scanning",
        config={
            **settings.model_dump(),
            "account_key": account_key,
            "preview": preview,
            "check_remote": check_remote,
            "plan_stamp": catalog.stamp if catalog else None,
            "scan_recorded": True,
        },
    )

    discovered_files = len(selection.files)
    discovered_bytes = sum(u.total_size for u in units)
    max_file_bytes = max(
        (max(u.primary_size, u.companion_size) for u in units),
        default=0,
    )

    if on_progress:
        on_progress(
            1,
            tr("scan.folder"),
            100.0,
            tr("scan.found", discovered_files, len(units)),
        )

    # --- Step 2: Hash & Deduplicate (In-Batch + Local DB) ---
    if on_progress:
        on_progress(2, tr("scan.duplicates"), 5.0, tr("scan.hashing"))

    readable: list[_CandidateUnit] = []
    clips: list[_CandidateUnit] = []
    refresh = len(sources) > 1 or catalog is not None or selection.smart is not None
    uncertain = 0
    items_to_insert: list[dict[str, Any]] = []

    in_batch_dup_count = 0
    in_batch_files = previous_files = 0
    in_batch_dup_bytes = 0
    local_db_dup_count = 0
    local_db_dup_bytes = 0
    remote_dup_count = 0
    remote_dup_bytes = 0
    to_transfer_count = 0
    to_transfer_bytes = 0
    live_pairs_to_transfer = 0
    unreadable = 0

    total_units = max(len(units), 1)
    for idx, u in enumerate(units, start=1):
        # Compute streaming SHA-256 (cached by path + size + mtime_ns)
        try:
            if u.smart:
                stat = checked_source(u.primary_path, u.smart)
                u.smart.update(device=stat.st_dev, inode=stat.st_ino)
            if u.primary_path in selection.conversion_errors:
                raise OSError("Could not read Motion Photo")
            if pair := selection.converted.get(u.primary_path):
                if (stat.st_dev, stat.st_ino) != (pair.device, pair.inode):
                    raise OSError("Changed Motion Photo")
                u.sha256 = pair.source_sha256
            elif u.smart and u.smart.get("clip"):
                offset, length = u.smart["clip"]
                u.sha256, digest = span_digest(u.primary_path, offset, length, whole=True)
                checked_source(u.primary_path, u.smart)
                store.put_cached_hash(
                    normalize_path_key(u.primary_path), u.primary_size, u.primary_mtime_ns, u.sha256
                )
                clips.append(
                    _CandidateUnit(
                        item_kind="motion_clip",
                        primary_path=u.primary_path,
                        companion_path=None,
                        filename=u.primary_path.stem + ".motion.mp4",
                        primary_size=length,
                        total_size=length,
                        companion_size=0,
                        primary_mtime_ns=u.primary_mtime_ns,
                        companion_mtime_ns=None,
                        captured_at=u.captured_at,
                        sha256=digest,
                        smart={**u.smart, "offset": offset, "length": length},
                    )
                )
            else:
                u.sha256 = _get_or_compute_hash(
                    store, u.primary_path, u.primary_size, u.primary_mtime_ns, refresh=refresh
                )
            if u.companion_path is not None and u.companion_mtime_ns is not None:
                u.companion_sha256 = _get_or_compute_hash(
                    store,
                    u.companion_path,
                    u.companion_size,
                    u.companion_mtime_ns,
                    refresh=refresh,
                )
        except OSError as exc:
            error = format_error(exc)
            unreadable += 1
            items_to_insert.append(
                {
                    "job_id": job.id,
                    "item_kind": u.item_kind,
                    "primary_path": str(u.primary_path),
                    "companion_path": str(u.companion_path) if u.companion_path else None,
                    "filename": u.filename,
                    "total_size_bytes": u.total_size,
                    "status": "failed",
                    "last_error_code": error.code,
                    "last_error_message": error.technical_detail,
                    "last_error_user_message": error.user_message,
                    "smart": u.smart,
                }
            )
            continue

        if on_progress and (idx % 25 == 0 or idx == len(units)):
            pct = round(idx * 100.0 / total_units, 1)
            on_progress(2, tr("scan.duplicates"), pct, tr("scan.checked", idx, len(units)))

        readable.append(u)

    del units
    if selection.smart:
        reconcile_dates(readable)
        if selection.converted:
            expanded = []
            for unit in readable:
                if pair := selection.converted.get(unit.primary_path):
                    expanded.extend(_motion_units(unit, pair))
                else:
                    expanded.append(unit)
            readable = expanded
            max_file_bytes = max(
                (max(u.primary_size, u.companion_size) for u in readable), default=0
            )
        readable.extend(clips)
    for u, duplicate_path in _deduplicate_units(readable, catalog):
        assert u.sha256
        status = "queued"
        skip_reason: str | None = None
        dup_of: str | None = None
        remote_id: str | None = None

        # Level 1: In-batch duplicate (e.g. Camera Roll vs Videos/Live Photos)
        if duplicate_path is not None:
            status = "skipped"
            skip_reason = "in_batch_duplicate"
            dup_of = duplicate_path
            in_batch_dup_count += 1
            in_batch_files += 2 if u.companion_path else 1
            in_batch_dup_bytes += u.total_size
        else:
            # Level 2: Previously completed in local SQLite
            prev_path = (
                None
                if catalog is not None
                else store.has_completed_sha256(
                    u.sha256,
                    service=service,
                    companion_sha256=u.companion_sha256,
                    account_key=account_key,
                )
            )
            if prev_path:
                status = "skipped"
                skip_reason = "already_uploaded_local"
                dup_of = prev_path
                local_db_dup_count += 1
                local_db_dup_bytes += u.total_size
            elif catalog is not None:
                # Partial Live Photos were split above. Intact pairs match both components.
                hit = catalog.matches.get((u.primary_size, u.sha256))
                if hit:
                    remote_id, filename = hit
                    status = "skipped"
                    skip_reason = "already_in_icloud"
                    dup_of = f"iCloud · {filename}"
                    remote_dup_count += 1
                    remote_dup_bytes += u.total_size
                else:
                    uncertain += int(catalog.uncertain(u.primary_size))
                    if u.companion_path:
                        uncertain += int(catalog.uncertain(u.companion_size))
            elif check_remote:
                # Level 3: Existing asset in cached remote iCloud index
                rmatch = store.find_remote_match(
                    service,
                    filename=u.filename,
                    size_bytes=u.primary_size,
                    checksum=u.sha256,
                    captured_at=u.captured_at,
                    account_key=account_key,
                )
                if rmatch and u.companion_path:
                    video_digest = _known_digest(
                        store, service, account_key, _live_video(rmatch), "live_photo_video"
                    )
                    if (
                        not rmatch.is_live_photo
                        or rmatch.live_video_size_bytes != u.companion_size
                        or video_digest != u.companion_sha256
                    ):
                        rmatch = None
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
        elif skip_reason != "in_batch_duplicate":
            previous_files += 2 if u.companion_path else 1

        if u.smart and catalog and (u.primary_size, u.sha256) in catalog.ambiguous:
            u.smart["ambiguous"] = True
            u.smart["warnings"].append("ambiguous_remote")
        items_to_insert.append(
            {
                "smart": u.smart,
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
        on_progress(3, tr("scan.cloud"), 50.0, tr("scan.saving"))

    del readable
    smart_summary = None
    if selection.smart:
        smart_summary = plan_summary(
            selection.smart, selection.options, smart_capabilities or {}, items_to_insert, job.id
        )
        smart_summary["exclusions"] = dict(
            Counter(reason for reason, _ in selection.exclusions.values())
        )
        save_plan(store, job.id, sources, selection.options, selection.smart, smart_summary)
    store.add_items_bulk(
        items_to_insert,
        exclusions=[
            (job.id, reason, str(path), size)
            for path, (reason, size) in selection.exclusions.items()
        ],
    )
    store.inherit_upload_checks(job.id)
    store.update_job_status(job.id, "ready")

    warnings: list[str] = []
    total: int | None = None
    missing = 0
    if catalog is not None:
        total, missing = catalog.total, catalog.missing
        if uncertain:
            warnings.append(tr("scan.uncertain", uncertain))
    elif check_remote and to_transfer_count:
        total, missing = store.remote_hash_coverage(service, account_key)
        if not total:
            warnings.append(tr("scan.empty_catalog"))
        elif missing:
            warnings.append(tr("scan.missing_hash", missing, total))
    if unreadable:
        warnings.append(tr("scan.unreadable", unreadable))
    if live_pairs_to_transfer:
        warnings.append(tr("scan.live_photo"))
    quota_sufficient = True
    if quota_available_bytes is not None and to_transfer_bytes > quota_available_bytes:
        quota_sufficient = False
        warnings.append(
            tr(
                "scan.quota",
                f"{to_transfer_bytes / 1024**3:.2f}",
                f"{quota_available_bytes / 1024**3:.2f}",
            )
        )

    if on_progress:
        on_progress(3, tr("scan.cloud"), 100.0, tr("scan.complete"))

    refreshed_job = store.get_job(job.id)
    assert refreshed_job is not None
    summary = DryRunSummary(
        smart_switch=smart_summary,
        job_id=job.id,
        direction="upload",
        source_root=source_label,
        target_root=service,
        discovered_files=discovered_files,
        discovered_bytes=discovered_bytes,
        in_batch_duplicate_count=in_batch_dup_count,
        in_batch_duplicate_files=in_batch_files,
        previous_duplicate_files=previous_files,
        in_batch_duplicate_bytes=in_batch_dup_bytes,
        local_db_duplicate_count=local_db_dup_count,
        local_db_duplicate_bytes=local_db_dup_bytes,
        remote_duplicate_count=remote_dup_count,
        remote_duplicate_bytes=remote_dup_bytes,
        to_transfer_count=to_transfer_count,
        to_transfer_bytes=to_transfer_bytes,
        live_photo_pairs=live_pairs_to_transfer,
        live_pairs_to_transfer=live_pairs_to_transfer,
        unreadable_count=unreadable,
        catalog_total=total,
        catalog_missing_hashes=missing,
        catalog_refreshed=catalog is not None,
        unverified_upload_files=uncertain,
        max_file_bytes=max_file_bytes,
        quota_available_bytes=quota_available_bytes,
        quota_sufficient=quota_sufficient,
        warnings=warnings,
    )
    return refreshed_job, summary


def _live_video(asset: RemoteAsset) -> RemoteAsset:
    base = Path(download_filename(asset.filename))
    suffix = "_live.MOV" if base.suffix.lower() == ".mov" else ".MOV"
    return asset.model_copy(
        update={
            "filename": base.stem + suffix,
            "size_bytes": asset.live_video_size_bytes or 0,
            "checksum": asset.live_video_checksum,
        }
    )


def _known_digest(
    store: StateStore, service: str, account_key: str | None, asset: RemoteAsset, variant: str
) -> str | None:
    if asset.checksum and re.fullmatch(r"[0-9a-fA-F]{64}", asset.checksum):
        return asset.checksum.lower()
    return store.resource_hash(service, account_key, asset, variant)


def _download_targets(
    folder: Path, resources: list[RemoteAsset], reserved: set[str]
) -> list[tuple[Path, bool]]:
    """Reserve one suffix for every part of a Live Photo and protect unrelated files."""
    index = 0
    while True:
        result = []
        keys: set[str] = set()
        for asset in resources:
            base = Path(download_filename(asset.filename))
            name = base.name if not index else f"{base.stem} ({index}){base.suffix}"
            key = name.casefold()
            part_key = key + ".lllarge.part"
            if key in reserved or part_key in reserved:
                break
            dest = folder / name
            exists = os.path.lexists(dest)
            if exists:
                if not (
                    asset.checksum
                    and not dest.is_symlink()
                    and dest.is_file()
                    and dest.stat().st_size == asset.size_bytes
                    and compute_sha256_streaming(dest) == asset.checksum
                ):
                    break
            elif os.path.lexists(folder / (name + ".lllarge.part")):
                break
            keys.update((key, part_key))
            result.append((dest, exists))
        else:
            reserved.update(keys)
            return result
        index += 1


def run_download_dry_run(
    *,
    store: StateStore,
    service: ServiceName,
    target_dir: Path,
    settings: UserSettings,
    remote_asset_ids: list[str] | None = None,
    preview: bool = False,
    album: str | None = None,
    year: str | None = None,
    media_type: str | None = None,
    search: str | None = None,
    account_key: str | None = None,
) -> tuple[JobRecord, DryRunSummary]:
    """Plan bulk or single-file download from iCloud into target_dir with disk free-space check."""
    resolved_target = target_dir.resolve()
    scope_desc = (
        f"{len(remote_asset_ids)} selected"
        if remote_asset_ids
        else search or album or year or media_type or "All Photos"
    )
    job = store.create_job(
        direction="download",
        service=service,
        source_root=f"{service}:{scope_desc}",
        target_root=str(resolved_target),
        status="scanning",
        config={**settings.model_dump(), "account_key": account_key, "preview": preview},
    )

    _, all_assets = store.browse_remote_index(
        service,
        album=album,
        year=year,
        media_type=media_type,
        search=search,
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

    reserved: set[str] = set()
    live_pairs = 0
    live_pairs_to_transfer = 0
    for asset in selected:
        variants = [("file", asset)]
        if asset.is_live_photo and settings.live_photo_mode != "still_only":
            variants.append(("live_photo_video", _live_video(asset)))
            live_pairs += 1
        resources = [
            original.model_copy(
                update={"checksum": _known_digest(store, service, account_key, original, variant)}
            )
            for variant, original in variants
        ]
        targets = _download_targets(resolved_target, resources, reserved)
        if len(variants) == 2 and not all(identical for _, identical in targets):
            live_pairs_to_transfer += 1
        for (kind, original), resource, (dest, identical) in zip(
            variants, resources, targets, strict=True
        ):
            max_file_bytes = max(max_file_bytes, resource.size_bytes)
            if identical:
                local_dup_count += 1
                local_dup_bytes += resource.size_bytes
            else:
                to_transfer_count += 1
                to_transfer_bytes += resource.size_bytes
            items_to_insert.append(
                {
                    "job_id": job.id,
                    "item_kind": kind,
                    "primary_path": str(dest),
                    "filename": dest.name,
                    "total_size_bytes": resource.size_bytes,
                    "sha256": resource.checksum,
                    "remote_fingerprint": original.checksum,
                    "captured_at": asset.created_at,
                    "status": "skipped" if identical else "queued",
                    "skip_reason": "already_exists_local" if identical else None,
                    "duplicate_of_path": str(dest) if identical else None,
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
            tr(
                "scan.disk_space",
                resolved_target,
                f"{to_transfer_bytes / 1024**3:.2f}",
                f"{free_disk / 1024**3:.2f}",
            )
        )

    refreshed_job = store.get_job(job.id)
    assert refreshed_job is not None
    summary = DryRunSummary(
        job_id=job.id,
        direction="download",
        source_root=job.source_root,
        target_root=str(resolved_target),
        discovered_files=len(items_to_insert),
        discovered_bytes=local_dup_bytes + to_transfer_bytes,
        live_photo_pairs=live_pairs,
        live_pairs_to_transfer=live_pairs_to_transfer,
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

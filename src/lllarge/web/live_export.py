"""User-requested Live Photo files. No staging or filesystem writes during uploads."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import uuid
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from lllarge.db.store import StateStore
from lllarge.platform.paths import download_filename, get_free_disk_bytes, to_os_path
from lllarge.scanner.live_conversion import (
    LivePhotoError,
    LivePhotoPlan,
    LiveResource,
    plan_live_photo,
)
from lllarge.scanner.metadata import STREAM_CHUNK_BYTES
from lllarge.scanner.smart_media import probe_media
from lllarge.scanner.smart_plan import checked_source
from lllarge.scanner.smart_roots import checked_stat, inside_backup
from lllarge.scanner.smart_switch import ScanCancelled, scan_smart_switch

Check = Callable[[], None]
Candidate = tuple[Path, dict, str | None]


class UnsafeTarget(ValueError):
    """Export to this location could alter sources or unrelated files."""


class _Changed(Exception):
    pass


def _folder(target: Path, sources: list[Path]) -> Path:
    try:
        if not target.is_absolute() or ".." in target.parts:
            raise UnsafeTarget
        if not stat.S_ISDIR(checked_stat(target, Path(target.anchor)).st_mode):
            raise UnsafeTarget
        root = target.resolve(strict=True) / "Live Photos"
        if any(root.is_relative_to(p.resolve()) for p in sources) or inside_backup(target):
            raise UnsafeTarget
        if os.path.lexists(root):
            if not stat.S_ISDIR(checked_stat(root, root.parent).st_mode) or inside_backup(root):
                raise UnsafeTarget
        return root
    except (OSError, RuntimeError, ValueError) as exc:
        raise UnsafeTarget from exc


def _digest(path: Path, check: Check) -> str:
    h = hashlib.sha256()
    with to_os_path(path).open("rb") as fp:
        while block := fp.read(STREAM_CHUNK_BYTES):
            check()
            h.update(block)
    return h.hexdigest()


def _matches(path: Path, resource: LiveResource, check: Check) -> bool:
    try:
        current = checked_stat(path, path.parent.parent)
    except (OSError, ValueError):
        return False
    if not stat.S_ISREG(current.st_mode) or current.st_size != resource.length:
        return False
    with to_os_path(path).open("rb") as fp:
        for block in resource.chunks():
            check()
            if fp.read(len(block)) != block:
                return False
        return not fp.read(1)


def _write_pair(root: Path, plan: LivePhotoPlan, source: Path, info: dict, check: Check) -> bool:
    """Publish only a complete directory. Preserve existing files, even incomplete pairs."""
    stem = download_filename(source.stem[:72])
    final = root / f"{stem}-{plan.identifier[:12]}"
    resources = [(stem + r.suffix, r) for r in (plan.still, plan.movie)]
    root.mkdir(exist_ok=True)
    checked_stat(root, root.parent)
    if os.path.lexists(final):
        if all(_matches(final / name, r, check) for name, r in resources):
            return False
        raise FileExistsError
    if get_free_disk_bytes(root) < plan.still.length + plan.movie.length:
        raise OSError(errno.ENOSPC, "Insufficient space")
    partial = root / f".{uuid.uuid4().hex}.lllarge.part"
    partial.mkdir()
    created = []
    try:
        for name, resource in resources:
            path = to_os_path(partial / name)
            h = hashlib.sha256()
            with path.open("xb") as fp:
                created.append(path)
                for block in resource.chunks():
                    check()
                    fp.write(block)
                    h.update(block)
            if path.stat().st_size != resource.length or _digest(path, check) != h.hexdigest():
                raise OSError(errno.EIO, "Output verification failed")
            if info.get("captured_at"):
                stamp = datetime.fromisoformat(info["captured_at"]).timestamp()
                os.utime(path, (stamp, stamp))
        check()
        checked_source(source, info)
        if os.path.lexists(final):
            raise FileExistsError
        to_os_path(partial).rename(to_os_path(final))
        return True
    except BaseException:
        for path in created:
            with suppress(OSError):
                path.unlink()
        with suppress(OSError):
            partial.rmdir()
        raise


def _selection(paths: list[Path], options: dict, stop: Callable[[], bool]) -> Iterable[Candidate]:
    opts = dict(options, include_ordinary=False)
    if opts.get("media_type", "all") == "all":
        opts["media_type"] = "photo"
    scan = scan_smart_switch(paths, opts, inspect_media=True, should_stop=stop)
    if not scan.backups or set(opts.get("backup_ids") or []) - {b["id"] for b in scan.backups}:
        raise ValueError("Missing backup")
    for item in scan.files:
        if not item.motion and not {"motion_invalid", "motion_conflict"}.intersection(
            item.warnings
        ):
            continue
        yield (
            item.path,
            {
                "source_size": item.size,
                "mtime_ns": item.mtime_ns,
                "motion_range": item.motion,
                "motion_time_us": item.motion_time_us,
                "captured_at": opts.get("date_overrides", {}).get(str(item.path), item.captured_at),
            },
            None,
        )


def _source_digest(path: Path, info: dict, expected: str | None, check: Check) -> str:
    try:
        before = checked_source(path, info)
    except OSError as exc:
        raise _Changed from exc
    digest = _digest(path, check)
    try:
        after = checked_source(path, info)
        if not os.path.samestat(before, after) or expected is not None and digest != expected:
            raise _Changed
    except OSError as exc:
        raise _Changed from exc
    return digest


def export_live_photos(
    target: Path,
    stop: Callable[[], bool],
    *,
    paths: list[Path] | None = None,
    options: dict | None = None,
    store: StateStore | None = None,
    job_id: str | None = None,
    file_id: int | None = None,
) -> dict:
    def check():
        if stop():
            raise ScanCancelled

    if job_id and store:
        sources = store.smart_sources(job_id)
        candidates = store.motion_items(job_id, file_id)
    elif paths:
        sources = paths
        candidates = _selection(paths, options or {}, stop)
    else:
        raise ValueError("Missing sources")
    root = _folder(target, sources)
    result = dict(
        created=0,
        existing=0,
        skipped=0,
        failed=0,
        bytes=0,
        estimated=0,
        target_dir=str(root),
        issues=[],
    )
    seen = set()
    found = False
    for source, info, expected in candidates:
        check()
        found = True
        try:
            if job_id and not expected:
                raise _Changed
            digest = _source_digest(source, info, expected, check)
            if digest in seen:
                result["skipped"] += 1
                continue
            if "motion_range" not in info:
                probe = probe_media(source, info["source_size"])
                info.update(motion_range=probe.motion, motion_time_us=probe.motion_time_us)
            if not info["motion_range"]:
                raise ValueError("Missing video")
            plan = plan_live_photo(
                source,
                tuple(info["motion_range"]),
                source_sha256=digest,
                motion_time_us=info.get("motion_time_us"),
            )
            if _write_pair(root, plan, source, info, check):
                result["created"] += 1
                result["bytes"] += plan.still.length + plan.movie.length
            else:
                result["existing"] += 1
            result["estimated"] += int(plan.inferred)
            seen.add(digest)
            continue
        except _Changed:
            reason = "changed"
        except LivePhotoError:
            reason = "unsupported"
        except ValueError:
            reason = "invalid"
        except FileExistsError:
            reason = "conflict"
        except OSError as exc:
            reason = "disk" if exc.errno in (errno.ENOSPC, errno.EIO, errno.EROFS) else "read"
        result["failed"] += 1
        if len(result["issues"]) < 50:
            result["issues"].append({"filename": source.name, "reason": reason})
    if file_id is not None and not found:
        raise KeyError(file_id)
    return result

"""Resume downloads and publish verified originals without replacing user files."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lllarge.errors import (
    PermanentAssetError,
    TransientNetworkError,
)
from lllarge.i18n import tr
from lllarge.models import ItemRecord
from lllarge.platform.paths import download_filename
from lllarge.scanner.metadata import compute_sha256_streaming

if TYPE_CHECKING:
    from lllarge.engine.runner import TransferEngine

logger = logging.getLogger("lllarge.engine")


def _check_part(path: Path, original: os.stat_result | None = None) -> os.stat_result:
    current = path.lstat()
    if (
        not stat.S_ISREG(current.st_mode)
        or current.st_nlink != 1
        or (original is not None and not os.path.samestat(original, current))
    ):
        raise PermanentAssetError(
            "Unsafe partial file",
            user_message=tr("msg.temp_changed"),
        )
    return current


def _publish_download(
    part: Path, dest: Path, original: os.stat_result, captured_at: str | None
) -> None:
    # os.replace must never target a user-chosen name: another program can
    # create it even after our last check. Rename inside a private directory
    # on the same volume, then expose the verified file only if the name is free.
    private = Path(tempfile.mkdtemp(prefix=".lllarge-", dir=dest.parent))
    verified = private / "verified.lllarge.part"

    def publish_as(target: Path) -> None:
        if os.name == "nt":
            os.rename(verified, target)  # Windows rename fails if target exists.
        else:
            os.link(verified, target, follow_symlinks=False)
            try:
                verified.unlink()
            except OSError:
                logger.warning("Could not remove the private link after publishing the download")

    try:
        os.replace(part, verified)
        try:
            moved = _check_part(verified, original)
            if moved.st_size != original.st_size or moved.st_mtime_ns != original.st_mtime_ns:
                raise PermanentAssetError(
                    "Partial changed during verification",
                    user_message=tr("msg.temp_changed"),
                )
            # Adjust the timestamp before exposing the name to other programs.
            if captured_at:
                try:
                    ts = datetime.fromisoformat(captured_at.replace("Z", "+00:00")).timestamp()
                    os.utime(verified, (ts, ts))
                except (ValueError, OSError, OverflowError):
                    logger.warning("Could not restore the original capture timestamp")
            publish_as(dest)
        except (OSError, PermanentAssetError):
            # Use the same no-clobber operation on rollback. Never replace a
            # different partial created in the meantime.
            publish_as(part)
            raise
    except FileExistsError as exc:
        raise PermanentAssetError(
            "Destination already exists",
            user_message=tr("msg.file_exists"),
        ) from exc
    finally:
        try:
            private.rmdir()
        except OSError:
            logger.warning("Could not remove the private download directory")


async def execute_download(
    engine: TransferEngine, item: ItemRecord, on_progress: Any, target_root: Path
) -> int:
    if not item.remote_asset_id:
        raise PermanentAssetError("Missing remote_asset_id for download item.")
    dest = Path(item.primary_path)
    if dest.parent.resolve() != target_root or download_filename(dest.name) != dest.name:
        raise PermanentAssetError("Invalid download target")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest.with_name(dest.name + ".lllarge.part")
    if os.path.lexists(dest):
        raise PermanentAssetError(
            "Destination already exists",
            user_message=tr("msg.file_exists"),
        )
    try:
        guard = part_path.open("xb")
    except FileExistsError:
        _check_part(part_path)
        guard = part_path.open("rb")
        created = False
    else:
        created = True
    # Bind ownership to the opened file, not a second lookup of its name.
    # Keeping the handle open also prevents replacement on Windows.
    comparable = item.sha256 and re.fullmatch(r"[0-9a-fA-F]{64}", item.sha256)
    digest = None
    with guard:
        part = _check_part(part_path, os.fstat(guard.fileno()))
        identity = f"{part.st_dev}:{part.st_ino}"
        if created:
            engine.store.remember_download_part(item.id, identity)
        elif not part.st_ino or not engine.store.owns_download_part(item.id, identity):
            raise PermanentAssetError(
                "Unknown partial file",
                user_message=tr("msg.foreign_partial"),
            )
        resume_offset = part.st_size if part.st_size < item.total_size_bytes else 0

        # Exclude an existing partial file from the throughput sample.
        def progress(done: int, total: int) -> None:
            on_progress(done, total, offset=resume_offset)

        # A crash can occur after the final byte but before publication.
        if comparable and item.sha256 and part.st_size == item.total_size_bytes > 0:
            candidate = await asyncio.to_thread(compute_sha256_streaming, part_path)
            current = _check_part(part_path, part)
            if current.st_mtime_ns != part.st_mtime_ns or current.st_size != part.st_size:
                raise PermanentAssetError("Partial changed during verification")
            if candidate == item.sha256.lower():
                digest = candidate
        if digest:
            written = part.st_size
        else:
            written = await engine.backend.download_asset(
                item.remote_asset_id,
                part_path,
                resume_offset=resume_offset,
                live_video=item.item_kind == "live_photo_video",
                expected_fingerprint=item.remote_fingerprint,
                on_progress=progress,
            )

    # Verify expected size when known
    received = _check_part(part_path, part)
    actual = received.st_size
    if (
        actual != written
        or not actual
        or (item.total_size_bytes > 0 and actual != item.total_size_bytes)
    ):
        raise TransientNetworkError(
            f"Incomplete download: expected {item.total_size_bytes} bytes, got {actual}."
        )
    if digest and received.st_mtime_ns != part.st_mtime_ns:
        raise PermanentAssetError("Partial changed after verification")
    if not digest and (comparable or item.remote_fingerprint):
        digest = await asyncio.to_thread(compute_sha256_streaming, part_path)
        if comparable and item.sha256 and digest != item.sha256.lower():
            raise TransientNetworkError("Downloaded SHA-256 mismatch")

    # Atomic rename into final path
    if (
        os.path.lexists(dest)
        or dest.parent.resolve() != target_root
        or _check_part(part_path, part).st_size != actual
    ):
        raise PermanentAssetError(
            "Download target changed during transfer",
            user_message=tr("msg.target_changed"),
        )
    _publish_download(part_path, dest, received, item.captured_at)
    if digest and item.remote_fingerprint and not comparable:
        engine.store.remember_resource_hash(item, actual, digest)

    return written

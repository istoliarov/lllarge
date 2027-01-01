"""Send one upload component or reconcile its previous registration."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lllarge.backends.base import (
    ConfirmationDeferred,
    ManagedUploadBackend,
    RegisteredUploadBackend,
    RegistrationCheckBackend,
    UploadReceipt,
    UploadResult,
)
from lllarge.backends.smart_switch import UploadMetadata
from lllarge.errors import (
    ConfirmationTimeout,
    PermanentAssetError,
    RequestDeferred,
)
from lllarge.i18n import tr
from lllarge.models import ItemRecord
from lllarge.platform.paths import normalize_path_key, to_os_path
from lllarge.scanner.metadata import compute_sha256_streaming
from lllarge.scanner.motion_upload import MOTION_PARTS, verified_resource
from lllarge.scanner.smart_plan import checked_source, span_digest

if TYPE_CHECKING:
    from lllarge.engine.runner import TransferEngine


async def execute_upload(
    engine: TransferEngine, item: ItemRecord, on_progress: Any
) -> UploadResult | None:
    """Issue one registered component. None means the confirmed still yielded to the MOV."""
    stop = engine._stop_flags[item.job_id]
    admitted_after = engine._rate_limited_until

    def can_send() -> bool:
        # An old worker must not become a second probe after a new cooldown expires.
        return (
            not stop.is_set()
            and engine._rate_limited_until <= admitted_after
            and time.monotonic() >= engine._rate_limited_until
        )

    primary = Path(item.primary_path)
    info_smart = json.loads(item.smart_json) if item.smart_json else None
    metadata = None
    resource = None
    if info_smart:
        if not item.sha256:
            raise PermanentAssetError("Unverified source", user_message=tr("msg.smart_changed"))
        try:
            checked_source(primary, info_smart)
            if item.item_kind in MOTION_PARTS:
                resource = await asyncio.to_thread(verified_resource, item, info_smart)
        except OSError as exc:
            raise PermanentAssetError(
                "Source changed", user_message=tr("msg.smart_changed")
            ) from exc
        metadata = UploadMetadata(
            captured_at=item.captured_at
            if info_smart["date_source"] not in {"modified", "mtime", "unknown"}
            else None,
            offset_minutes=info_smart.get("offset_minutes"),
            offset=info_smart.get("offset", 0),
            length=info_smart.get("length"),
            filename=item.filename,
            resource=resource,
            resource_sha256=item.sha256 if resource else None,
        )
    elif item.item_kind in MOTION_PARTS:
        raise PermanentAssetError("Missing Motion Photo plan")
    sources = [(primary, item.sha256)]
    if item.item_kind == "live_photo_pair":
        if not item.companion_path:
            raise PermanentAssetError("Missing Live Photo companion path")
        companion = Path(item.companion_path)
        sources.append((companion, item.companion_sha256))
    snapshots = []
    for path, expected in sources:
        info = to_os_path(path).stat()
        snapshots.append((path, info))
        if resource:
            # verified_resource checked the complete source and derived hashes together.
            continue
        if metadata and metadata.length is not None:
            _, cached = await asyncio.to_thread(span_digest, path, metadata.offset, metadata.length)
        elif expected and (item.upload_uncertain or info_smart):
            cached = await asyncio.to_thread(compute_sha256_streaming, path)
        else:
            cached = engine.store.get_cached_hash(
                normalize_path_key(path), info.st_size, info.st_mtime_ns
            )
            if expected and cached is None:
                cached = await asyncio.to_thread(compute_sha256_streaming, path)
        if expected and cached != expected:
            raise PermanentAssetError(
                "Source changed after scan",
                user_message=tr("msg.file_changed"),
            )
    if not can_send():
        raise ConfirmationDeferred
    pair = item.item_kind == "live_photo_pair"
    staged = pair and isinstance(engine.backend, RegisteredUploadBackend)
    video = staged and bool(item.remote_asset_id)
    size = item.total_size_bytes
    if staged:
        # Only the current component's receipt, original size and hash belong to this
        # registration. A confirmed frame is an offset, never newly transferred bytes.
        if sum(info.st_size for _, info in snapshots) != item.total_size_bytes:
            raise PermanentAssetError("Live Photo size changed after scan")
        size = snapshots[int(video)][1].st_size
        offset = snapshots[0][1].st_size if video else 0
        sources = [sources[int(video)]]

        def progress(done: int, _total: int) -> None:
            on_progress(offset + done, item.total_size_bytes, offset=offset)

        if offset:
            progress(0, size)
    else:
        progress = on_progress
    result = await _send_or_reconcile(engine, item, sources, progress, can_send, metadata)
    if isinstance(result, UploadReceipt):
        _check_upload_sources(snapshots)
        if not item.pending_asset_id:
            engine.store.remember_upload_receipt(item.id, result.master_id, result.asset_id)
        engine._confirming[item.id] = item.job_id
        engine._progress[item.job_id].finish(item.id)
        engine._capacity_changed.set()
        if not can_send():
            raise ConfirmationDeferred
        assert isinstance(engine.backend, RegisteredUploadBackend)
        started = time.monotonic()
        outcome = "failed"
        try:
            result = await engine.backend.confirm_upload(result, size, can_poll=can_send)
            outcome = "confirmed"
        except (ConfirmationDeferred, RequestDeferred):
            outcome = "deferred"
            raise
        except ConfirmationTimeout:
            outcome = "timeout"
            raise
        finally:
            engine.events.publish(
                "confirmation_result",
                {
                    "outcome": outcome,
                    "seconds": time.monotonic() - started,
                },
            )
    _check_upload_sources(snapshots)
    expected = sources[0][1]
    if (
        not result.verified
        or not result.remote_asset_id.strip()
        or (pair and not staged and not result.companion_remote_asset_id)
        or (video and item.remote_asset_id == result.remote_asset_id)
        or result.remote_size_bytes != size
        or (
            result.remote_checksum
            and expected
            and re.fullmatch(r"[0-9a-fA-F]{64}", result.remote_checksum)
            and result.remote_checksum.lower() != expected
        )
    ):
        error = PermanentAssetError(
            "Unconfirmed upload or metadata mismatch",
            user_message=tr("msg.upload_unconfirmed"),
        )
        error.upload_uncertain = True
        raise error
    if staged:
        if not video:
            engine.store.queue_live_video(item.id, result.remote_asset_id)
            return None
        assert item.remote_asset_id
        return UploadResult(
            remote_asset_id=item.remote_asset_id,
            companion_remote_asset_id=result.remote_asset_id,
            remote_size_bytes=item.total_size_bytes,
        )
    return result


def _check_upload_sources(snapshots: list[tuple[Path, os.stat_result]]) -> None:
    for path, before in snapshots:
        try:
            after = to_os_path(path).stat()
            stable = (
                os.path.samestat(before, after)
                and before.st_mtime_ns == after.st_mtime_ns
                and before.st_size == after.st_size
            )
        except OSError:
            stable = False
        if not stable:
            error = PermanentAssetError(
                "Upload source changed during transfer",
                user_message=tr("msg.source_changed"),
            )
            error.upload_uncertain = True
            raise error


async def _send_or_reconcile(
    engine: TransferEngine,
    item: ItemRecord,
    sources: list[tuple[Path, str | None]],
    on_progress: Any,
    can_send: Callable[[], bool],
    metadata: UploadMetadata | None = None,
) -> UploadResult | UploadReceipt:
    primary = sources[0][0]
    kwargs = {"metadata": metadata} if metadata else {}
    if (
        item.pending_master_id
        and item.pending_asset_id
        and isinstance(engine.backend, RegisteredUploadBackend)
    ):
        return UploadReceipt(item.pending_master_id, item.pending_asset_id)
    if item.upload_uncertain:
        # The server may have committed before the process lost its response.
        # With a durable still ID only the video could have been in flight.
        video_pending = len(sources) == 2 and bool(item.remote_asset_id)
        path, digest = sources[1 if video_pending else 0]
        size = to_os_path(path).stat().st_size
        if metadata:
            size = metadata.size(size)
        filename = metadata.filename if metadata and metadata.filename else path.name
        found = None
        if item.last_error_code == "RegistrationCheck":
            if digest and isinstance(engine.backend, RegistrationCheckBackend):
                found = await engine.backend.check_registration(
                    filename,
                    size,
                    digest,
                    can_poll=can_send,
                )
            engine.events.publish(
                "registration_cache",
                {
                    "action": "verified" if found else "unresolved",
                },
            )
            if not found:
                error = PermanentAssetError(
                    "Registration needs final verification",
                    code="UploadUnconfirmed",
                )
                error.upload_uncertain = True
                raise error
        elif digest:
            found = await engine.backend.find_uploaded_file(filename, size, digest)
        if not found or not found.strip():
            raise PermanentAssetError(
                "No verified original after interruption",
                code="UploadUnconfirmed",
                user_message=(tr("msg.recovery_failed", path.name)),
            )
        if len(sources) == 1 or video_pending:
            return UploadResult(
                remote_asset_id=(item.remote_asset_id or found) if video_pending else found,
                companion_remote_asset_id=found if video_pending else None,
                remote_size_bytes=item.total_size_bytes if video_pending else size,
            )
        # The backend must persist the still ID before sending the video.
        engine.store.update_item_status(item.id, "in_progress", remote_asset_id=found)
        item.remote_asset_id = found
    if len(sources) == 2:  # Legacy backend handles both parts in a single call.
        if not can_send():
            raise ConfirmationDeferred
        # A confirmed still contributes to pair progress but is not sent again.
        offset = to_os_path(primary).stat().st_size if item.remote_asset_id else 0
        if offset:
            on_progress(offset, item.total_size_bytes, offset=offset)
        return await engine.backend.upload_live_photo_pair(
            primary,
            sources[1][0],
            content_identifier=item.content_identifier,
            confirmed_still_id=item.remote_asset_id,
            on_still_confirmed=lambda remote_id: engine.store.update_item_status(
                item.id, "in_progress", remote_asset_id=remote_id
            ),
            on_progress=lambda done, total: on_progress(done, total, offset=offset),
        )
    if isinstance(engine.backend, ManagedUploadBackend):
        return await engine.backend.register_upload(
            primary,
            on_progress=on_progress,
            can_send=can_send,
            **kwargs,
        )
    if isinstance(engine.backend, RegisteredUploadBackend):
        return await engine.backend.register_upload(primary, on_progress=on_progress, **kwargs)
    return await engine.backend.upload_file(primary, on_progress=on_progress, **kwargs)

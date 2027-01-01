"""Small fingerprints for repeatable, diskless Motion Photo uploads."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from lllarge.models import ItemRecord
from lllarge.scanner.live_conversion import LivePhotoError, LiveResource, plan_live_photo
from lllarge.scanner.metadata import compute_sha256_streaming
from lllarge.scanner.smart_plan import checked_source
from lllarge.scanner.smart_switch import SmartFile

MOTION_PARTS = {"motion_still", "motion_movie"}


@dataclass(frozen=True, slots=True)
class PartFingerprint:
    suffix: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class PairFingerprint:
    source_sha256: str
    device: int
    inode: int
    identifier: str
    inferred: bool
    still: PartFingerprint
    movie: PartFingerprint


def fingerprint(file: SmartFile) -> PairFingerprint:
    """Discard generated headers before moving to the next file or waiting on iCloud."""
    assert file.motion
    info = {"source_size": file.size, "mtime_ns": file.mtime_ns}
    before = checked_source(file.path, info)
    info.update(inode=before.st_ino, device=before.st_dev)
    digest = compute_sha256_streaming(file.path)
    plan = plan_live_photo(
        file.path, file.motion, source_sha256=digest, motion_time_us=file.motion_time_us
    )
    still = PartFingerprint(plan.still.suffix, plan.still.length, plan.still.sha256())
    movie = PartFingerprint(plan.movie.suffix, plan.movie.length, plan.movie.sha256())
    checked_source(file.path, info)
    return PairFingerprint(
        digest, before.st_dev, before.st_ino, plan.identifier, plan.inferred, still, movie
    )


def verified_resource(item: ItemRecord, info: dict) -> LiveResource:
    """Regenerate exactly the reviewed representation, including on retry after an update."""
    source = Path(item.primary_path)
    checked_source(source, info)
    if compute_sha256_streaming(source) != info["source_sha256"]:
        raise OSError("Changed Motion Photo")
    try:
        plan = plan_live_photo(
            source,
            tuple(info["motion_range"]),
            source_sha256=info["source_sha256"],
            motion_time_us=info.get("motion_time_us"),
        )
        resource = plan.still if item.item_kind == "motion_still" else plan.movie
        if (
            plan.identifier != item.content_identifier
            or resource.length != item.total_size_bytes
            or resource.sha256() != item.sha256
        ):
            raise OSError("Changed Live Photo output")
    except LivePhotoError as exc:
        raise OSError("Cannot reproduce Live Photo output") from exc
    checked_source(source, info)
    return resource

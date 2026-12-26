"""Streaming SHA-256 hasher and zero-copy EXIF/QuickTime/Live Photo metadata extractor."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from lllarge.platform.paths import to_os_path

STREAM_CHUNK_BYTES = 256 * 1024  # 256 KB fixed streaming buffer

_UUID_RE = re.compile(
    rb"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)
_EXIF_DATE_RE = re.compile(rb"(\d{4}):(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})")
_FILENAME_DATE_RE = re.compile(r"(\d{4})[_-](\d{2})[_-](\d{2})[_-](\d{2})[_-](\d{2})")


@dataclass(slots=True)
class MediaMetadata:
    captured_at: str | None = None
    content_identifier: str | None = None
    has_still_image_time: bool = False


def compute_sha256_streaming(path: Path, chunk_size: int = STREAM_CHUNK_BYTES) -> str:
    """Hash a file of arbitrary size (e.g. 2.6 GB MOV) with O(1) RAM and read-only open."""
    h = hashlib.sha256()
    with open(to_os_path(path), "rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _extract_uuid_near_marker(blob: bytes, marker: bytes, window: int = 256) -> str | None:
    idx = blob.find(marker)
    if idx == -1:
        return None
    snippet = blob[idx : idx + len(marker) + window]
    m = _UUID_RE.search(snippet)
    return m.group(0).decode("ascii").upper() if m else None


def _extract_exif_date(blob: bytes) -> str | None:
    m = _EXIF_DATE_RE.search(blob)
    if not m:
        return None
    y, mo, d, hh, mm, ss = (int(g) for g in m.groups())
    if 1990 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
        return f"{y:04d}-{mo:02d}-{d:02d}T{hh:02d}:{mm:02d}:{ss:02d}Z"
    return None


def _extract_date_from_filename_or_mtime(path: Path) -> str | None:
    m = _FILENAME_DATE_RE.search(path.name)
    if m:
        y, mo, d, hh, mm = (int(g) for g in m.groups())
        if 1990 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}T{hh:02d}:{mm:02d}:00Z"
    try:
        ts = to_os_path(path).stat().st_mtime
        return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")
    except OSError:
        return None


def extract_media_metadata(path: Path) -> MediaMetadata:
    """
    Lightweight, read-only metadata peek (reads at most 128 KB head + 128 KB tail).
    Never reads multi-gigabyte video payloads into RAM.
    """
    ext = path.suffix.lower()
    os_path = to_os_path(path)
    meta = MediaMetadata()

    try:
        size = os_path.stat().st_size
        head = b""
        tail = b""
        peek = 128 * 1024
        with open(os_path, "rb") as fh:
            head = fh.read(peek)
            if size > peek:
                fh.seek(max(0, size - peek))
                tail = fh.read(peek)
    except OSError:
        meta.captured_at = _extract_date_from_filename_or_mtime(path)
        return meta

    combined = head + tail

    if ext in {".mov", ".mp4", ".m4v"}:
        meta.has_still_image_time = b"still-image-time" in combined
        meta.content_identifier = _extract_uuid_near_marker(
            combined, b"content.identifier"
        )
    elif ext in {".heic", ".heif", ".jpg", ".jpeg", ".dng"}:
        meta.captured_at = _extract_exif_date(head) or _extract_exif_date(tail)
        # Apple MakerNote / XMP ContentIdentifier in HEIC/JPG
        cid = _extract_uuid_near_marker(combined, b"ContentIdentifier")
        if cid is None:
            cid = _extract_uuid_near_marker(combined, b"content.identifier")
        meta.content_identifier = cid

    if meta.captured_at is None:
        meta.captured_at = _extract_date_from_filename_or_mtime(path)

    return meta

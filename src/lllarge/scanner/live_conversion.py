"""Reopenable, read-only resources for the two parts of a derived Apple Live Photo."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import struct
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from lllarge.scanner.live_heic import heic_parts
from lllarge.scanner.live_movie import LivePhotoError, Part, movie_parts
from lllarge.scanner.smart_media import _read

_STREAM_BLOCK = 256 * 1024
_MAX_HEADER = 1024 * 1024
_SCAN_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")


def _version(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _source(path: Path) -> BinaryIO:
    if path.is_symlink() or path.is_junction() or path.resolve() != path.absolute():
        raise LivePhotoError("Unsafe Live Photo source")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise LivePhotoError("Not a media file")
    return path.open("rb")


@dataclass(frozen=True, slots=True)
class LiveResource:
    suffix: str
    length: int
    _path: Path
    _version: tuple[int, int, int, int]
    _parts: tuple[Part, ...]

    def chunks(self, chunk_size: int = _STREAM_BLOCK) -> Iterator[bytes]:
        if chunk_size < 1:
            raise ValueError("Invalid stream chunk size")
        limit = min(chunk_size, _STREAM_BLOCK)
        with _source(self._path) as fp:
            if _version(os.fstat(fp.fileno())) != self._version:
                raise LivePhotoError("Source changed after planning")
            for part in self._parts:
                if isinstance(part, bytes):
                    for pos in range(0, len(part), limit):
                        yield part[pos : pos + limit]
                    continue
                start, remaining = part
                fp.seek(start)
                while remaining:
                    block = fp.read(min(remaining, limit))
                    if not block:
                        raise LivePhotoError("Truncated Live Photo source")
                    remaining -= len(block)
                    yield block
            if _version(os.fstat(fp.fileno())) != self._version:
                raise LivePhotoError("Source changed during streaming")

    def sha256(self) -> str:
        digest = hashlib.sha256()
        for block in self.chunks():
            digest.update(block)
        return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class LivePhotoPlan:
    identifier: str
    still: LiveResource
    movie: LiveResource
    still_time_us: int
    inferred: bool


def _maker_note(identifier: str) -> bytes:
    # The independent big-endian Apple IFD uses offsets from the maker note itself.
    value = identifier.encode("ascii") + b"\0"
    directory = struct.pack(">HHHIII", 1, 17, 2, len(value), 32, 0)
    return b"Apple iOS\0\0\1MM" + directory + value


def _exif_with_id(tiff: bytes, identifier: str) -> bytes:
    """Append replacement directories; leave existing TIFF value and GPS offsets intact."""
    if not tiff:
        tiff = b"II*\0\x08\0\0\0" + bytes(6)
    if tiff[:4] not in (b"II*\0", b"MM\0*"):
        raise LivePhotoError("Invalid Exif header")
    endian = "<" if tiff.startswith(b"II") else ">"
    out = bytearray(tiff)

    def append(value: bytes) -> int:
        if len(out) % 2:
            out.append(0)
        start = len(out)
        out.extend(value)
        return start

    def directory(offset: int) -> tuple[dict[int, bytes], bytes]:
        count = struct.unpack_from(endian + "H", tiff, offset)[0]
        end = offset + 2 + count * 12
        if offset < 8 or count > 2048 or end + 4 > len(tiff):
            raise LivePhotoError("Invalid Exif directory")
        entries = {}
        for pos in range(offset + 2, end, 12):
            key = struct.unpack_from(endian + "H", tiff, pos)[0]
            if key in entries:
                raise LivePhotoError("Duplicate Exif tag")
            entries[key] = tiff[pos : pos + 12]
        return entries, tiff[end : end + 4]

    def put(entries: dict[int, bytes], link: bytes) -> int:
        data = b"".join(entries[tag] for tag in sorted(entries))
        return append(struct.pack(endian + "H", len(entries)) + data + link)

    main, next_image = directory(struct.unpack_from(endian + "I", tiff, 4)[0])
    if 0x8769 in main:
        _, kind, count, offset = struct.unpack(endian + "HHII", main[0x8769])
        if kind != 4 or count != 1:
            raise LivePhotoError("Bad Exif pointer")
        details, next_ifd = directory(offset)
    else:
        details, next_ifd = {}, bytes(4)
    note = _maker_note(identifier)
    details[0x927C] = struct.pack(endian + "HHII", 0x927C, 7, len(note), append(note))
    main[0x8769] = struct.pack(endian + "HHII", 0x8769, 4, 1, put(details, next_ifd))
    struct.pack_into(endian + "I", out, 4, put(main, next_image))
    return bytes(out)


def _next_marker(fp: BinaryIO, start: int, limit: int) -> int:
    while start + 1 < limit:
        block = _read(fp, start, min(_STREAM_BLOCK, limit - start))
        match = _SCAN_MARKER.search(block)
        if match:
            return start + match.start()
        start += len(block) - 1
    raise LivePhotoError("Missing JPEG end marker")


def _jpeg_parts(fp: BinaryIO, limit: int, identifier: str) -> list[Part]:
    if limit < 4 or _read(fp, 0, 2) != b"\xff\xd8":
        raise LivePhotoError("Unsupported still image")
    pos = 2
    tiff = None
    skipped = []
    frame = scan = False
    for _ in range(512):
        if pos + 2 > limit:
            raise LivePhotoError("Truncated JPEG")
        marker, code = _read(fp, pos, 2)
        if marker != 255:
            raise LivePhotoError("Invalid JPEG marker")
        if code == 255:
            pos += 1
            continue
        if code == 0xD9 and frame and scan:
            pos += 2
            break
        length = int.from_bytes(_read(fp, pos + 2, 2))
        end = pos + length + 2
        if length < 2 or end > limit or (not scan and end > _MAX_HEADER):
            raise LivePhotoError("Invalid JPEG segment")
        if code == 0xE1:
            app = _read(fp, pos + 4, length - 2)
            if app.startswith(b"Exif\0\0"):
                if tiff is not None:
                    raise LivePhotoError("Ambiguous JPEG Exif")
                tiff = app[6:]
                skipped.append((pos, end))
            elif app.startswith(b"http://ns.adobe.com/") and (
                b"MotionPhoto" in app or b"MicroVideo" in app or b"xmp/extension" in app
            ):
                skipped.append((pos, end))
        if code in (0xC0, 0xC1, 0xC2):
            frame = True
        if code == 0xDA:
            scan = True
            pos = _next_marker(fp, end, limit)
        else:
            pos = end
    else:
        raise LivePhotoError("Too many JPEG segments")
    payload = b"Exif\0\0" + _exif_with_id(tiff or b"", identifier)
    if len(payload) > 65533:
        raise LivePhotoError("Exif segment exceeds the JPEG limit")
    parts: list[Part] = [b"\xff\xd8\xff\xe1" + (len(payload) + 2).to_bytes(2) + payload]
    start = 2
    for lo, hi in skipped:
        if lo > start:
            parts.append((start, lo - start))
        start = hi
    parts.append((start, pos - start))
    return parts


def plan_live_photo(
    path: Path,
    motion: tuple[int, int],
    *,
    source_sha256: str,
    motion_time_us: int | None = None,
) -> LivePhotoPlan:
    """Build two constant-space stream recipes. The caller supplies the original digest."""
    if not re.fullmatch(r"[a-fA-F0-9]{64}", source_sha256):
        raise LivePhotoError("Missing source SHA-256")
    key = "urn:lllarge:live:1:" + source_sha256.lower()
    identifier = str(uuid.uuid5(uuid.NAMESPACE_URL, key)).upper()
    path = path.absolute()
    start, size = motion
    with _source(path) as fp:
        version = _version(os.fstat(fp.fileno()))
        if start < 4 or size < 16 or start + size > version[2]:
            raise LivePhotoError("Invalid embedded movie range")
        try:
            if path.suffix.lower() in (".heic", ".heif"):
                suffix = ".heic"
                still = heic_parts(fp, start, size, lambda data: _exif_with_id(data, identifier))
            else:
                suffix = ".jpg"
                still = _jpeg_parts(fp, start, identifier)
            movie, time = movie_parts(fp, start, size, identifier, motion_time_us)
        except LivePhotoError:
            raise
        except (ValueError, struct.error, OverflowError) as exc:
            raise LivePhotoError("Malformed Motion Photo container") from exc
        if _version(os.fstat(fp.fileno())) != version:
            raise LivePhotoError("Source changed during conversion")

    def resource(suffix: str, parts: list[Part]) -> LiveResource:
        length = sum(len(p) if isinstance(p, bytes) else p[1] for p in parts)
        return LiveResource(suffix, length, path, version, tuple(parts))

    return LivePhotoPlan(
        identifier,
        resource(suffix, still),
        resource(".mov", movie),
        time,
        motion_time_us in (None, -1),
    )

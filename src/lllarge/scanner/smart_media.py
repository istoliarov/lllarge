"""Bounded, read-only probes of Smart Switch media headers and embedded resources."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO
from xml.etree import ElementTree as ET

PHOTO_EXTS = {".jpg", ".jpeg", ".heic", ".heif", ".dng", ".raw", ".png", ".webp", ".gif"}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".3gp"}
_PHOTO_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"avif"}
_FILENAME = re.compile(
    r"(?<!\d)(\d{4})[-_]?(\d\d)[-_]?(\d\d)[-_ T](\d\d)[-_:]?(\d\d)[-_:]?(\d\d)(?!\d)"
)
_MIB = 1024 * 1024


@dataclass(slots=True)
class Probe:
    date: datetime | None = None
    motion: tuple[int, int] | None = None
    motion_time_us: int | None = None
    warning: str | None = None


def filename_date(name: str) -> datetime | None:
    matches = _FILENAME.findall(name)
    if len(matches) == 1:
        try:
            return datetime(*map(int, matches[0]))
        except ValueError:
            pass
    return None


def _exif(tiff: bytes) -> datetime | None:
    """Follow IFD0 -> ExifIFD, ignoring preview images and unstructured text."""
    if not tiff.startswith((b"II*\x00", b"MM\x00*")):
        return None
    order = "little" if tiff[:2] == b"II" else "big"

    def number(pos: int, size: int) -> int:
        if pos + size > len(tiff):
            raise ValueError
        return int.from_bytes(tiff[pos : pos + size], order)

    def tags(pos: int) -> Iterator[tuple[int, int, int, int]]:
        count = number(pos, 2)
        if count > 1024 or pos + 2 + count * 12 > len(tiff):
            raise ValueError
        for start in range(pos + 2, pos + 2 + count * 12, 12):
            yield number(start, 2), number(start + 2, 2), number(start + 4, 4), start + 8

    try:
        sub = next(
            number(v, 4)
            for tag, kind, count, v in tags(number(4, 4))
            if tag == 0x8769 and kind == 4 and count == 1
        )
        result = {}
        for tag, kind, count, v in tags(sub):
            if tag in (0x9003, 0x9011, 0x9291) and kind == 2 and 0 < count <= 32:
                start = number(v, 4) if count > 4 else v
                if start + count > len(tiff):
                    raise ValueError
                result[tag] = tiff[start : start + count].rstrip(b"\0").decode("ascii")
        day = datetime.strptime(result[0x9003], "%Y:%m:%d %H:%M:%S")
        tick = result.get(0x9291, "")
        if tick.isdigit():
            day = day.replace(microsecond=int(tick[:6].ljust(6, "0")))
        offset = result.get(0x9011, "")
        if re.fullmatch(r"[+-](?:0\d|1[0-4]):[0-5]\d", offset):
            minutes = int(offset[1:3]) * 60 + int(offset[4:])
            if minutes <= 14 * 60:
                zone = timezone(timedelta(minutes=minutes if offset[0] == "+" else -minutes))
                day = day.replace(tzinfo=zone)
        return day
    except (KeyError, ValueError, StopIteration):
        return None


def _read(fp: BinaryIO, pos: int, size: int) -> bytes:
    fp.seek(pos)
    data = fp.read(size)
    if len(data) != size:
        raise ValueError("Truncated metadata")
    return data


def _boxes(
    fp: BinaryIO, start: int, end: int, budget: list[int]
) -> Iterator[tuple[bytes, int, int]]:
    while start < end:
        budget[0] -= 1
        if end - start < 8 or budget[0] < 0:
            raise ValueError("Bad box count")
        raw = _read(fp, start, 8)
        length = int.from_bytes(raw[:4]) or end - start
        header = 8
        if length == 1:
            if end - start < 16:
                raise ValueError("Truncated box")
            length = int.from_bytes(_read(fp, start + 8, 8))
            header = 16
        if not header <= length <= end - start:
            raise ValueError("Invalid box length")
        yield raw[4:], start + header, start + length
        start += length


def _video_info(fp: BinaryIO, offset: int, length: int, *, clip: bool) -> datetime | None:
    date = None
    budget = [2048]
    media = video = False
    for typ, pos, end in _boxes(fp, offset, offset + length, budget):
        if typ == b"mdat":
            media |= end > pos
        if typ != b"moov":
            continue
        for kind, body, stop in _boxes(fp, pos, end, budget):
            if kind == b"mvhd" and stop - body >= 8:
                version = _read(fp, body, 1)[0]
                size = 8 if version == 1 else 4
                if version not in (0, 1) or body + 4 + size > stop:
                    continue
                seconds = int.from_bytes(_read(fp, body + 4, size))
                if 0 < seconds < 6_217_056_000:
                    date = datetime(1904, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds)
            if clip and kind == b"trak":
                for box, begin, last in _boxes(fp, body, stop, budget):
                    if box != b"mdia":
                        continue
                    for tag, lo, hi in _boxes(fp, begin, last, budget):
                        if tag == b"hdlr" and hi - lo >= 12:
                            video |= _read(fp, lo + 8, 4) == b"vide"
        if not clip:
            break
    if clip and not (media and video):
        raise ValueError("No video track")
    return date


def _xmp(data: bytes, size: int, result: Probe) -> set[tuple[int, int]]:
    ranges = set()
    if b"MotionPhoto" not in data and b"MicroVideo" not in data:
        return ranges
    # Only finite XMP packets. Do not process XML entities or external resources.
    if b"<!" in data or b"\0" in data:
        raise ValueError("Unsafe XMP")
    root = ET.fromstring(data)
    lengths = []
    for node in root.iter():
        tags = {k.split("}")[-1]: v for k, v in node.attrib.items()}
        for key in ("MotionPhotoPresentationTimestampUs", "MicroVideoPresentationTimestampUs"):
            if key in tags and tags[key] != "-1":
                stamp = int(tags[key])
                if not 0 <= stamp < 2**63:
                    raise ValueError("Invalid timestamp")
                result.motion_time_us = stamp
        if "MicroVideoOffset" in tags:
            offset = int(tags["MicroVideoOffset"])
            ranges.add((size - offset, offset))
        if "Semantic" in tags:
            length = int(tags.get("Length", "0"))
            padding = int(tags.get("Padding", "0"))
            if length < 0 or padding < 0:
                raise ValueError("Invalid length")
            lengths.append((tags["Semantic"], tags.get("Mime"), length, padding))
    cursor = size
    for semantic, mime, length, padding in reversed(lengths):
        cursor -= length + padding
        if semantic == "MotionPhoto" and mime == "video/mp4":
            ranges.add((cursor, length))
        if cursor < 0:
            raise ValueError("Bad XMP directory")
    return ranges


def _sef(fp: BinaryIO, size: int) -> set[tuple[int, int]]:
    """Offsets in the SEF directory are relative to the start of SEFH, backwards."""
    ranges = set()
    if size < 20:
        return ranges
    tail = _read(fp, size - 8, 8)
    if tail[4:] != b"SEFT":
        return ranges
    length = int.from_bytes(tail[:4], "little")
    if not 12 <= length <= min(size - 8, 12 * 1025):
        raise ValueError("Bad SEF table")
    base = size - 8 - length
    table = _read(fp, base, length)
    count = int.from_bytes(table[8:12], "little")
    if table[:4] != b"SEFH" or 12 + count * 12 != length:
        raise ValueError("Bad SEF table")
    blocks = []
    pointers = []
    for i in range(12, length, 12):
        start = base - int.from_bytes(table[i + 4 : i + 8], "little")
        block = int.from_bytes(table[i + 8 : i + 12], "little")
        if start < 0 or start + block > base:
            raise ValueError("Bad SEF offset")
        blocks.append((start, start + block))
        if table[i + 2 : i + 4] != b"\x30\x0a":
            continue
        if block < 24:
            raise ValueError("Short SEF record")
        header = _read(fp, start, 24)
        if (
            header[2:4] != b"\x30\x0a"
            or int.from_bytes(header[4:8], "little") != 16
            or header[8:] != b"MotionPhoto_Data"
        ):
            raise ValueError("Bad SEF record")
        # Samsung's mpv2 payload is an absolute, big-endian range. The enclosing
        # directory uses relative, little-endian offsets, not the same convention.
        if block == 36:
            ref = _read(fp, start + 24, 12)
            if ref[:4] != b"mpv2":
                raise ValueError("Unknown SEF video pointer")
            pointers.append((int.from_bytes(ref[4:8]), int.from_bytes(ref[8:])))
        else:
            ranges.add((start + 24, block - 24))
    for start, amount in pointers:
        end = start + amount
        if (
            start < 4
            or amount < 16
            or end > base
            or any(start < hi and lo < end for lo, hi in blocks)
        ):
            raise ValueError("SEF video pointer intersects metadata")
        ranges.add((start, amount))
    return ranges


def _jpeg_metadata(fp: BinaryIO, size: int) -> Iterator[bytes]:
    pos = 2
    for _ in range(128):
        if pos + 4 > min(size, _MIB):
            return
        header = _read(fp, pos, 4)
        if header[0] != 255 or header[1] in (0xDA, 0xD9):
            return
        length = int.from_bytes(header[2:])
        if length < 2 or pos + 2 + length > size:
            return
        if header[1] == 0xE1:
            yield _read(fp, pos + 4, length - 2)
        pos += length + 2


def _photo(fp: BinaryIO, size: int, ext: str, result: Probe) -> None:
    ranges = set()
    try:
        if ext in (".jpg", ".jpeg"):
            for entry in _jpeg_metadata(fp, size):
                if entry.startswith(b"Exif\0\0"):
                    result.date = _exif(entry[6:])
                if entry.startswith(b"http://ns.adobe.com/xap/1.0/\0"):
                    ranges.update(_xmp(entry.split(b"\0", 1)[1].strip(b"\0 "), size, result))
        elif ext in (".dng", ".raw"):
            result.date = _exif(_read(fp, 0, min(size, 256 * 1024)))
        elif ext in (".heic", ".heif"):
            head = _read(fp, 0, min(size, 256 * 1024))
            pos = head.find(b"Exif\0\0")
            if pos != -1:
                result.date = _exif(head[pos + 6 :])
            start, end = head.find(b"<x:xmpmeta"), head.find(b"</x:xmpmeta>")
            if 0 <= start < end:
                ranges.update(_xmp(head[start : end + 12], size, result))
        samsung = _sef(fp, size)
        if len(samsung) == len(ranges) == 1 and ranges != samsung:
            # An XMP length relative to EOF can be displaced by a trailing SEF
            # directory. Only reconcile exact lengths (or the same start with
            # the trailer included), never search the file for a plausible MP4.
            x, n = next(iter(ranges))
            origin, count = next(iter(samsung))
            if (
                x + n == size
                and origin + count < size
                and (x == origin or (n == count and n >= 16 and _read(fp, x + 4, 4) != b"ftyp"))
            ):
                ranges.clear()
        ranges.update(samsung)
        if len(ranges) > 1:
            result.warning = "motion_conflict"
        elif ranges:
            start, length = ranges.pop()
            if start < 4 or length < 16 or start + length > size:
                raise ValueError("Invalid movie range")
            if _read(fp, start + 4, 4) != b"ftyp":
                raise ValueError("Missing movie header")
            _video_info(fp, start, length, clip=True)
            result.motion = (start, length)
    except (ValueError, ET.ParseError, LookupError):
        result.warning = "motion_invalid"


def probe_media(path: Path, size: int) -> Probe:
    """Verify type by signature. An invalid auxiliary movie never invalidates a still."""
    ext = path.suffix.lower()
    result = Probe()
    with path.open("rb") as fp:
        head = fp.read(32)
        bmff = len(head) >= 12 and head[4:8] == b"ftyp"
        if ext in VIDEO_EXTS:
            if not (
                (bmff and head[8:12] not in _PHOTO_BRANDS)
                or (ext == ".mov" and head[4:8] in (b"moov", b"mdat", b"wide"))
            ):
                raise ValueError("Bad movie signature")
            result.date = _video_info(fp, 0, size, clip=False)
        else:
            valid = {
                ".jpg": head.startswith(b"\xff\xd8\xff"),
                ".jpeg": head.startswith(b"\xff\xd8\xff"),
                ".png": head.startswith(b"\x89PNG\r\n\x1a\n"),
                ".gif": head.startswith((b"GIF87a", b"GIF89a")),
                ".webp": head[:4] == b"RIFF" and head[8:12] == b"WEBP",
                ".heif": bmff and head[8:12] in _PHOTO_BRANDS,
                ".heic": bmff and head[8:12] in _PHOTO_BRANDS,
                ".dng": head.startswith((b"II*\0", b"MM\0*")),
                ".raw": head.startswith((b"II*\0", b"MM\0*")),
            }
            if not valid.get(ext):
                raise ValueError("Bad image signature")
            _photo(fp, size, ext, result)
    return result

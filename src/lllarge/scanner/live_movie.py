"""Make a QuickTime movie from an ordinary self-contained, unfragmented MP4.

Only headers are materialized. Compressed samples are copied by the caller from the
given source ranges. Every chunk in every retained track is mapped to its new mdat.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from typing import BinaryIO

from lllarge.scanner.smart_media import _boxes, _read

type Part = bytes | tuple[int, int]
_MAX_MOOV = 4 * 1024**2
_MATRIX = struct.pack(">9I", 65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
_INDEX = b"\0\0\0\1"
_SAMPLE = b"\0\0\0\t" + _INDEX + b"\xff"
_UINT = 0xFFFFFFFF


class LivePhotoError(ValueError):
    """The selected still and clip cannot be repackaged safely."""


def _check(ok: bool, reason: str = "Invalid MP4 metadata") -> None:
    if not ok:
        raise LivePhotoError(reason)


def _u32(*values: int) -> bytes:
    return struct.pack(f">{len(values)}I", *values)


def _atom(kind: bytes, *parts: bytes) -> bytes:
    content = b"".join(parts)
    return _u32(len(content) + 8) + kind + content


def _full(kind: bytes, *parts: bytes, flags: int = 0) -> bytes:
    return _atom(kind, _u32(flags), *parts)


def _number(data: memoryview, offset: int = 0, width: int = 4) -> int:
    _check(0 <= offset <= len(data) - width)
    return int.from_bytes(data[offset : offset + width])


def _children(data: memoryview, pos: int = 0) -> Iterator[tuple[bytes, memoryview]]:
    count = 0
    while pos < len(data):
        count += 1
        _check(count <= 512)
        length = _number(data, pos)
        kind = bytes(data[pos + 4 : pos + 8])
        header = 8
        if length == 1:
            length = _number(data, pos + 8, 8)
            header = 16
        _check(header <= length <= len(data) - pos)
        yield kind, data[pos + header : pos + length]
        pos += length


def _one(data: memoryview, name: bytes) -> memoryview:
    matches = [payload for kind, payload in _children(data) if kind == name]
    _check(len(matches) == 1)
    return matches[0]


def _identifier(identifier: str) -> bytes:
    namespace = _atom(b"mdta", b"com.apple.quicktime.content.identifier")
    data = _atom(b"data", _u32(1, 0), identifier.encode("ascii"))
    return _atom(
        b"meta",
        _full(b"hdlr", _u32(0), b"mdta", bytes(13)),
        _full(b"keys", _INDEX, namespace),
        _atom(b"ilst", _atom(_INDEX, data)),
    )


def _timed_track(video: int, track: int, tick: int, scale: int, offset: int) -> bytes:
    # A single signed 8-bit annotation. The edit list places that sample on the
    # presentation timeline, independent of the source video's decode order.
    key = _atom(b"keyd", b"mdta", b"com.apple.quicktime.still-image-time")
    kind = _atom(b"dtyp", _u32(0, 65))
    keys = _atom(b"keys", _atom(_INDEX, key, kind))
    entry = _atom(b"mebx", bytes(6), b"\0\1", keys)
    positions = (
        _full(b"stco", _u32(1, offset))
        if offset <= _UINT
        else _full(b"co64", _INDEX, offset.to_bytes(8))
    )
    table = _atom(
        b"stbl",
        _full(b"stsd", _INDEX, entry),
        _full(b"stts", _u32(1, 1, 1)),
        _full(b"stsc", _u32(1, 1, 1, 1)),
        _full(b"stsz", _u32(len(_SAMPLE), 1)),
        positions,
    )
    header = _full(b"gmin", struct.pack(">6H", 64, 32768, 32768, 32768, 0, 0))
    local = _full(b"dref", _INDEX, _full(b"alis", flags=1))
    base = _atom(
        b"minf",
        _atom(b"gmhd", header),
        _full(b"hdlr", b"dhlralisappl", bytes(9)),
        _atom(b"dinf", local),
        table,
    )
    media = _atom(
        b"mdia",
        _full(b"mdhd", _u32(0, 0, scale, 1, 0)),
        _full(b"hdlr", b"mhlrmetaappl", bytes(9)),
        base,
    )
    tkhd = _full(b"tkhd", _u32(0, 0, track, 0, tick + 1), bytes(16), _MATRIX, bytes(8), flags=7)
    edits = _u32(2, tick, _UINT, 65536) if tick else _INDEX
    timeline = _atom(b"edts", _full(b"elst", edits, _u32(1, 0, 65536)))
    return _atom(b"trak", tkhd, timeline, _atom(b"tref", _atom(b"cdsc", _u32(video))), media)


def _track_info(track: memoryview) -> tuple[int, int, memoryview, bytes]:
    head = _one(track, b"tkhd")
    version = _number(head, 0, 1)
    _check(version <= 1 and len(head) >= (96 if version else 84))
    track_id = _number(head, 20 if version else 12)
    duration = _number(head, 28 if version else 20, 8 if version else 4)
    media = _one(track, b"mdia")
    handler = bytes(_one(media, b"hdlr")[8:12])
    _check(handler in (b"vide", b"soun"), "Unsupported additional MP4 track")
    info = _one(media, b"minf")
    dref = _one(_one(info, b"dinf"), b"dref")
    refs = list(_children(dref, 8))
    _check(
        _number(dref, 4) == len(refs) == 1
        and refs[0][0] in (b"url ", b"alis")
        and _number(refs[0][1]) == 1,
        "External MP4 samples are not supported",
    )
    table = _one(info, b"stbl")
    desc = _one(table, b"stsd")
    entries = list(_children(desc, 8))
    _check(_number(desc, 4) == len(entries) == 1)
    codec, sample = entries[0]
    _check(_number(sample, 6, 2) == 1)
    if handler == b"vide":
        _check(codec in (b"avc1", b"hvc1"), "Unsupported Live Photo video codec")
        _check(_number(sample, 24, 2) > 0 and _number(sample, 26, 2) > 0)
        expected = b"avcC" if codec == b"avc1" else b"hvcC"
        config = _one(sample[78:], expected)
        _check(len(config) >= (7 if codec == b"avc1" else 23) and config[0] == 1)
    else:
        _check(codec == b"mp4a" and len(sample) >= 28, "Unsupported Live Photo audio")
    return track_id, duration, table, handler


def _table(data: memoryview, width: int) -> int:
    count = _number(data, 4)
    _check(0 < count <= 200_000 and len(data) == 8 + count * width)
    return count


def _relocate(table: memoryview, ranges: list[tuple[int, int, int]]) -> None:
    offsets = [(k, v) for k, v in _children(table) if k in (b"stco", b"co64")]
    _check(len(offsets) == 1)
    kind, chunks = offsets[0]
    width = 4 if kind == b"stco" else 8
    count = _table(chunks, width)
    sizes = _one(table, b"stsz")
    fixed, samples = _number(sizes, 4), _number(sizes, 8)
    _check(0 < samples <= 200_000 and len(sizes) == (12 if fixed else 12 + 4 * samples))
    times = _one(table, b"stts")
    _check(sum(_number(times, 8 + i * 8) for i in range(_table(times, 8))) == samples)
    sc = _one(table, b"stsc")
    rules = _table(sc, 12)
    _check(_number(sc, 8) == 1)
    index = 0
    for rule in range(rules):
        start = _number(sc, 8 + rule * 12)
        stop = _number(sc, 20 + rule * 12) if rule + 1 < rules else count + 1
        per_chunk = _number(sc, 12 + rule * 12)
        _check(1 <= start < stop <= count + 1 and _number(sc, 16 + rule * 12) == 1)
        _check(per_chunk > 0 and index + (stop - start) * per_chunk <= samples)
        for number in range(start - 1, stop - 1):
            pos = 8 + number * width
            old = _number(chunks, pos, width)
            length = (
                per_chunk * fixed
                if fixed
                else sum(_number(sizes, 12 + i * 4) for i in range(index, index + per_chunk))
            )
            index += per_chunk
            _check(length > 0)
            for lo, hi, target in ranges:
                if lo <= old and old + length <= hi:
                    new = target + old - lo
                    _check(new < 1 << (8 * width), "Chunk offset overflow")
                    chunks[pos : pos + width] = new.to_bytes(width)
                    break
            else:
                raise LivePhotoError("Chunk points outside MP4 media")
    _check(index == samples)


def movie_parts(
    fp: BinaryIO, start: int, length: int, identifier: str, time_us: int | None
) -> tuple[list[Part], int]:
    """Return a stream recipe and the actual anchor rounded to the movie timescale."""
    moov = None
    segments = []
    for number, (kind, pos, end) in enumerate(_boxes(fp, start, start + length, [128])):
        if not number:
            _check(kind == b"ftyp" and end - pos >= 8)
        if kind == b"moov":
            _check(moov is None and 0 < end - pos <= _MAX_MOOV)
            moov = memoryview(bytearray(_read(fp, pos, end - pos)))
        elif kind == b"mdat":
            _check(pos < end and len(segments) < 16)
            segments.append((pos, end - pos))
        else:
            _check(kind in (b"ftyp", b"free", b"skip", b"wide", b"uuid"), "Unsupported MP4 layout")
    if moov is None or not segments:
        raise LivePhotoError("Missing MP4 media")
    _check(not any(kind == b"mvex" for kind, _ in _children(moov)), "Fragmented MP4")
    head = _one(moov, b"mvhd")
    version = _number(head, 0, 1)
    _check(version <= 1 and len(head) == (112 if version else 100))
    scale = _number(head, 20 if version else 12)
    duration = _number(head, 24 if version else 16, 8 if version else 4)
    _check(0 < scale <= 1_000_000_000 and 0 < duration < _UINT)
    ftyp = _atom(b"ftyp", b"qt  ", _u32(0), b"qt  ")
    total = sum(n for _, n in segments) + len(_SAMPLE)
    mdat = (
        _u32(total + 8) + b"mdat"
        if total + 8 <= _UINT
        else _u32(1) + b"mdat" + (total + 16).to_bytes(8)
    )
    ranges = []
    position = len(ftyp) + len(mdat)
    for original, size in segments:
        ranges.append((original - start, original - start + size, position))
        position += size
    video = video_duration = 0
    ids = set()
    tracks = []
    for kind, track in _children(moov):
        if kind != b"trak":
            continue
        track_id, ticks, table, handler = _track_info(track)
        _check(track_id and track_id not in ids)
        ids.add(track_id)
        if handler == b"vide":
            _check(not video and 0 < ticks <= duration, "Ambiguous video timeline")
            video, video_duration = track_id, ticks
        _relocate(table, ranges)
        tracks.append(_atom(b"trak", track))
    _check(bool(video), "No video track")
    if time_us in (None, -1):
        tick = video_duration // 2
    else:
        _check(0 <= time_us * scale < video_duration * 1_000_000, "Invalid still time")
        tick = min((time_us * scale + 500_000) // 1_000_000, video_duration - 1)
    new_id = max(ids) + 1
    _check(new_id < _UINT)
    head[-4:] = _u32(new_id + 1)
    track = _timed_track(video, new_id, tick, scale, position)
    metadata = _atom(b"moov", _atom(b"mvhd", head), *tracks, track, _identifier(identifier))
    return [ftyp, mdat, *segments, _SAMPLE, metadata], (tick * 1_000_000 + scale // 2) // scale

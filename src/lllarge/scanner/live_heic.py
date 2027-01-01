"""Relocate an existing HEIC Exif item without rewriting compressed HEVC tiles."""

from __future__ import annotations

from collections.abc import Callable
from typing import BinaryIO

from lllarge.scanner.live_movie import (
    LivePhotoError,
    Part,
    _atom,
    _children,
    _number,
    _one,
)
from lllarge.scanner.smart_media import _boxes, _read

_MAX_META = 1024 * 1024
_BLANK_XMP = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
    b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"/>'
    b"</x:xmpmeta>"
)


def _require(valid: bool) -> None:
    if not valid:
        raise LivePhotoError("Unsupported HEIC item layout")


def _metadata_ids(meta: memoryview) -> tuple[int, set[int]]:
    iinf = _one(meta, b"iinf")
    width = 4 if _number(iinf, 0, 1) else 2
    count = _number(iinf, 4, width)
    exif = []
    xmp = set()
    seen = set()
    for kind, entry in _children(iinf, 4 + width):
        version = _number(entry, 0, 1)
        _require(kind == b"infe" and version in (2, 3))
        field = 2 if version == 2 else 4
        item = _number(entry, 4, field)
        _require(item not in seen and _number(entry, 4 + field, 2) == 0)
        seen.add(item)
        content = bytes(entry[6 + field : 10 + field])
        if content == b"Exif":
            exif.append(item)
        if content == b"mime" and b"application/rdf+xml\0" in bytes(entry[10 + field :]):
            xmp.add(item)
    _require(len(seen) == count and len(exif) == 1)
    return exif[0], xmp


def heic_parts(
    fp: BinaryIO, start: int, length: int, convert: Callable[[bytes], bytes]
) -> list[Part]:
    """Keep all existing offsets except those for the derivative's Exif and motion XMP."""
    end = start
    for header in (8, 16):
        if start >= header and _read(fp, start - header + 4, 4) == b"mpvd":
            size = int.from_bytes(_read(fp, start - header, 4))
            if header == 16:
                _require(size == 1)
                size = int.from_bytes(_read(fp, start - 8, 8))
            _require(size in (0, header + length))
            end = start - header
            break
    if start >= 24 and _read(fp, start - 16, 16) == b"MotionPhoto_Data":
        end = start - 24
    media = []
    meta_at = None
    for number, (typ, pos, stop) in enumerate(_boxes(fp, 0, end, [128])):
        if not number:
            _require(typ == b"ftyp" and _read(fp, pos, 4) in (b"heic", b"heix", b"mif1"))
        if typ == b"meta":
            _require(meta_at is None and 4 < stop - pos <= _MAX_META)
            meta_at = pos + 4
            meta = memoryview(bytearray(_read(fp, meta_at, stop - meta_at)))
        elif typ == b"mdat":
            # A zero-length mdat would consume the appended metadata container.
            _require(_read(fp, pos - 8, 4) != bytes(4) or _read(fp, pos - 4, 4) != b"mdat")
            media.append((pos, stop))
        else:
            _require(typ in (b"ftyp", b"free", b"skip", b"uuid"))
    if meta_at is None or not media:
        raise LivePhotoError("Missing HEIC metadata")
    exif_id, xmp_ids = _metadata_ids(meta)
    iloc = _one(meta, b"iloc")
    version = _number(iloc, 0, 1)
    _require(version <= 2)
    widths = _number(iloc, 4, 2)
    off, size, base, index = [(widths >> bits) & 15 for bits in (12, 8, 4, 0)]
    _require(off in (4, 8) and size in (4, 8) and base in (0, 4, 8) and index in (0, 4, 8))
    if not version:
        _require(index == 0)
    cursor = 6

    def take(width: int) -> int:
        nonlocal cursor
        cursor += width
        return _number(iloc, cursor - width, width)

    field = 4 if version == 2 else 2
    count = take(field)
    _require(0 < count <= 512)
    modified = bytearray()
    seen = set()
    for _ in range(count):
        item = take(field)
        _require(item not in seen)
        seen.add(item)
        method = take(2) if version else 0
        _require(method in (0, 1) and take(2) == 0)
        original_base = take(base)
        extents = take(2)
        _require(0 < extents <= 512)
        for _ in range(extents):
            take(index)
            ptr = cursor
            address = original_base + take(off)
            amount = take(size)
            if method == 0:
                _require(any(lo <= address < address + amount <= hi for lo, hi in media))
            if item != exif_id and item not in xmp_ids:
                continue
            _require(method == 0 and extents == 1 and 0 < amount <= _MAX_META)
            payload = _read(fp, address, amount)
            if item == exif_id:
                tiff = 4 + int.from_bytes(payload[:4])
                _require(tiff + 8 <= amount)
                replacement = payload[:tiff] + convert(payload[tiff:])
            elif b"MotionPhoto" in payload or b"MicroVideo" in payload:
                replacement = _BLANK_XMP
            else:
                continue
            new = end + 8 + len(modified) - original_base
            _require(new >= 0 and len(modified) + len(replacement) <= _MAX_META)
            iloc[ptr : ptr + off] = new.to_bytes(off)
            iloc[ptr + off : ptr + off + size] = len(replacement).to_bytes(size)
            modified.extend(replacement)
    _require(exif_id in seen and cursor == len(iloc))
    return [
        (0, meta_at),
        bytes(meta),
        (meta_at + len(meta), end - meta_at - len(meta)),
        _atom(b"mdat", modified),
    ]

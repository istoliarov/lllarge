"""Small synthetic TIFF, ISO-BMFF, XMP and Samsung SEF containers."""

import hashlib
import struct
from datetime import UTC, datetime

import pytest

from lllarge.scanner.live_conversion import plan_live_photo
from lllarge.scanner.smart_media import probe_media
from synthetic_motion import motion_jpeg as synthetic_jpeg
from synthetic_motion import synthetic_mp4


def box(tag, value):
    return struct.pack(">I4s", len(value) + 8, tag) + value


def app1(payload):
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def video(version=0, handler=b"vide"):
    header = box(b"ftyp", b"isom" + bytes(4))
    day = datetime(2020, 1, 1, tzinfo=UTC) - datetime(1904, 1, 1, tzinfo=UTC)
    mvhd = bytes([version, 0, 0, 0]) + int(day.total_seconds()).to_bytes(4 if version == 0 else 8)
    trak = box(b"trak", box(b"mdia", box(b"hdlr", bytes(8) + handler)))
    return header + box(b"mdat", b"pixels") + box(b"moov", box(b"mvhd", mvhd) + trak)


def probe(tmp_path, data, name="image.jpg"):
    path = tmp_path / name
    path.write_bytes(data)
    return probe_media(path, len(data))


@pytest.mark.parametrize("version", [0, 1])
def test_quicktime_dates_and_malformed_boxes(tmp_path, version):
    info = probe(tmp_path, video(version), "movie.mp4")
    assert info.date == datetime(2020, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError):
        probe(tmp_path, video(version)[:-1], "movie.mp4")


def test_movie_skip_large_mdat(tmp_path):
    path = tmp_path / "movie.mov"
    # Non-materialised sparse media simulated using a virtual reader.
    import io

    from lllarge.scanner.smart_media import _video_info

    length = 50 * 1024**3
    front = struct.pack(">I4sQ", 1, b"mdat", length)
    tail = video(1)

    class Virtual(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 16
            return super().read(size)

        def seek(self, offset, whence=0):
            return super().seek(offset if offset == 0 or offset == 8 else offset - length + 16)

    with Virtual(front + tail) as stream:
        assert _video_info(stream, 0, length + len(tail), clip=False).year == 2020
    assert not path.exists()


@pytest.mark.parametrize("endian", ["<", ">"])
def test_exif_datetime_original_and_offset(tmp_path, endian):
    def pack(fmt, *values):
        return struct.pack(endian + fmt, *values)

    tiff = (b"II" if endian == "<" else b"MM") + pack("HI", 42, 8)
    tiff += pack("H", 1) + pack("HHII", 0x8769, 4, 1, 26) + bytes(4)
    tiff += pack("H", 3) + pack("HHII", 0x9003, 2, 20, 68)
    tiff += pack("HHII", 0x9011, 2, 7, 88)
    tiff += pack("HHI4s", 0x9291, 2, 4, b"123\0") + bytes(4)
    tiff += b"2020:01:01 00:05:00\0+02:00\0"
    data = b"\xff\xd8" + app1(b"Exif\0\0" + tiff) + b"\xff\xd9"
    date = probe(tmp_path, data).date
    assert date.isoformat() == "2020-01-01T00:05:00.123000+02:00"
    assert date.astimezone(UTC).day == 31
    assert not probe(tmp_path, b"\xff\xd8\xff\xd92020:01:01 00:05:00").date


def motion_jpeg(movie, *, length=None, legacy=False):
    length = len(movie) if length is None else length
    if legacy:
        xml = f'<x xmlns:GCamera="urn:cam" GCamera:MicroVideoOffset="{length}"/>'
    else:
        xml = (
            '<x xmlns:Item="urn:item" MotionPhotoPresentationTimestampUs="12345">'
            '<Item:Item Item:Semantic="Primary" Item:Mime="image/jpeg"/>'
            f'<Item:Item Item:Semantic="MotionPhoto" Item:Mime="video/mp4" Item:Length="{length}"/>'
            "</x>"
        )
    return (
        b"\xff\xd8" + app1(b"http://ns.adobe.com/xap/1.0/\0" + xml.encode()) + b"\xff\xd9" + movie
    )


def test_motion_xmp_and_bad_offsets(tmp_path):
    movie = video()
    for legacy in (False, True):
        data = motion_jpeg(movie, legacy=legacy)
        info = probe(tmp_path, data)
        assert info.motion == (len(data) - len(movie), len(movie))
        assert info.motion_time_us == (None if legacy else 12345)
    for data in (
        motion_jpeg(movie, length=999_999),
        motion_jpeg(movie, length=0),
        motion_jpeg(video(handler=b"soun")),
        motion_jpeg(movie[:-8]),
    ):
        info = probe(tmp_path, data)
        assert not info.motion and info.warning == "motion_invalid"
    assert not probe(tmp_path, b"\xff\xd8\xff\xd9MotionPhoto_Data" + movie).motion


def test_motion_sef(tmp_path):
    movie = video()
    code = b"\0\0\x30\x0a"
    block = code + struct.pack("<I", 16) + b"MotionPhoto_Data" + movie
    table = b"SEFH" + struct.pack("<II", 1, 1) + code + struct.pack("<II", len(block), len(block))
    data = b"\xff\xd8\xff\xd9" + block + table + struct.pack("<I", len(table)) + b"SEFT"
    info = probe(tmp_path, data)
    assert info.motion == (28, len(movie))
    broken = data[:-16] + struct.pack("<I", len(data) + 1) + data[-12:]
    invalid = probe(tmp_path, broken)
    assert invalid.warning == "motion_invalid" and not invalid.motion


def _samsung(data, extra=b""):
    code = b"\0\0\x30\x0a"
    block = code + struct.pack("<I", 16) + b"MotionPhoto_Data" + data
    table = b"SEFH" + struct.pack("<II", 1, 1 + len(extra) // 12)
    table += code + struct.pack("<II", len(block), len(block)) + extra
    return block + table + struct.pack("<I", len(table)) + b"SEFT"


@pytest.mark.parametrize("pointer", [True, False])
@pytest.mark.parametrize("xmp", [True, False])
def test_sef_video_through_live_photo_plan(tmp_path, pointer, xmp):
    movie = synthetic_mp4(audio=True)
    image = synthetic_jpeg(audio=True)[: -len(movie)]
    if not xmp:
        image = image[:2] + image[4 + int.from_bytes(image[4:6]) :]
    if pointer:
        ref = b"mpv2" + struct.pack(">II", len(image), len(movie))
        source = image + movie + _samsung(ref)
    else:
        source = image + _samsung(movie)
    path = tmp_path / "motion.jpg"
    path.write_bytes(source)
    info = probe_media(path, len(source))
    assert not info.warning and info.motion == (source.index(movie), len(movie))
    plan = plan_live_photo(
        path,
        info.motion,
        source_sha256=hashlib.sha256(source).hexdigest(),
        motion_time_us=info.motion_time_us,
    )
    assert plan.inferred == (not xmp)
    assert plan.still_time_us == 500_000
    still = b"".join(plan.still.chunks())
    assert still.endswith(b"\xff\xd9") and b"SEFT" not in still
    assert plan.identifier.encode() in still and plan.identifier.encode() in b"".join(
        plan.movie.chunks()
    )
    assert path.read_bytes() == source


def test_sef_rejects_conflicting_lengths_and_unsafe_pointers(tmp_path):
    movie = synthetic_mp4()
    image = synthetic_jpeg()[: -len(movie)]
    bare = image[:2] + image[4 + int.from_bytes(image[4:6]) :]
    for payload in (
        b"mpv2" + struct.pack(">II", len(bare), len(movie) + 1),
        b"mpv2" + struct.pack(">II", len(bare) + len(movie) + 8, 16),
        b"mpv2" + struct.pack("<II", len(bare), len(movie)),
        b"mpv2" + struct.pack(">II", 0xFFFFFFFF, 64),
        b"fake" + struct.pack(">II", len(bare), len(movie)),
    ):
        bad = probe(tmp_path, bare + movie + _samsung(payload))
        assert bad.motion is None and bad.warning == "motion_invalid"
    # Even a real movie cannot act as an independent pointer target if another
    # indexed Samsung metadata record owns the same bytes.
    ref = b"mpv2" + struct.pack(">II", len(bare), len(movie))
    owner = struct.pack("<III", 1, len(movie) + 36, len(movie))
    assert not probe(tmp_path, bare + movie + _samsung(ref, owner)).motion
    conflicting = image.replace(
        f'Length="{len(movie)}"'.encode(), f'Length="{len(movie) + 1}"'.encode()
    )
    bad = probe(tmp_path, conflicting + _samsung(movie))
    assert bad.motion is None and bad.warning == "motion_conflict"

"""Entirely synthetic JPEG + AVC/MP4 Motion Photo, with no third-party media."""

import hashlib
import io
import os
import struct
import subprocess
from uuid import UUID

import pytest

from lllarge.scanner.live_conversion import LivePhotoError, plan_live_photo
from lllarge.scanner.live_movie import movie_parts
from lllarge.scanner.smart_media import probe_media
from synthetic_motion import _jpeg, app, atom, motion_jpeg, synthetic_mp4, words


def _plan(tmp_path, data, stamp=500_000):
    source = tmp_path / "motion.jpg"
    source.write_bytes(data)
    probe = probe_media(source, len(data))
    assert probe.motion and probe.motion_time_us == 500_000
    return plan_live_photo(
        source, probe.motion, source_sha256=hashlib.sha256(data).hexdigest(), motion_time_us=stamp
    )


def _atom(blob, tag, occurrence=1):
    pos = 0
    for _ in range(occurrence):
        pos = blob.index(tag, pos) + 4
    size = int.from_bytes(blob[pos - 8 : pos - 4])
    assert 8 <= size <= len(blob) - pos + 8
    return blob[pos : pos + size - 8]


def _read_exif(image):
    assert image[:4] == b"\xff\xd8\xff\xe1" and image[6:12] == b"Exif\0\0"
    tiff = image[12 : 4 + int.from_bytes(image[4:6])]
    order = "<" if tiff[:2] == b"II" else ">"

    def directory(pos):
        count = struct.unpack_from(order + "H", tiff, pos)[0]
        entries = [struct.unpack_from(order + "HHII", tiff, pos + 2 + 12 * i) for i in range(count)]
        return {tag: (kind, length, offset) for tag, kind, length, offset in entries}

    tags = directory(struct.unpack_from(order + "I", tiff, 4)[0])
    exif = directory(tags[0x8769][2])
    kind, length, pos = exif[0x927C]
    note = tiff[pos : pos + length]
    assert kind == 7 and note[:14] == b"Apple iOS\0\0\1MM"
    count, tag, typ, size, offset = struct.unpack_from(">HHHII", note, 14)
    assert (count, tag, typ, size) == (1, 17, 2, 37)
    return tags, note[offset : offset + size - 1].decode("ascii")


@pytest.mark.parametrize("fast,wide,ver", [(False, False, 0), (True, False, 1), (True, True, 0)])
def test_paired_resources_and_sample_offsets(tmp_path, fast, wide, ver):
    source = motion_jpeg(fast_start=fast, co64=wide, version=ver)
    plan = _plan(tmp_path, source)
    assert not plan.inferred and plan.still_time_us == 500_000
    assert str(UUID(plan.identifier)).upper() == plan.identifier
    assert plan.still.suffix == ".jpg" and plan.movie.suffix == ".mov"
    image, movie = (b"".join(res.chunks(11)) for res in (plan.still, plan.movie))
    assert _read_exif(image)[1] == plan.identifier
    assert image.endswith(_jpeg()) and b"MotionPhoto" not in image and b"ftyp" not in image
    assert movie[4:12] == b"ftypqt  "
    assert _atom(movie, b"data")[8:].decode("ascii") == plan.identifier
    assert b"com.apple.quicktime.content.identifier" in movie
    assert b"com.apple.quicktime.still-image-time" in _atom(movie, b"mebx")
    assert _atom(movie, b"dtyp") == words(0, 65)
    assert _atom(movie, b"cdsc") == words(3)
    assert _atom(movie, b"elst") == words(0, 2, 500, 0xFFFFFFFF, 65536, 1, 0, 65536)
    assert _atom(movie, b"mvhd")[-4:] == words(5)
    old_media = _atom(source, b"mdat")
    offset = int.from_bytes(_atom(movie, b"co64" if wide else b"stco")[8:])
    assert movie[offset : offset + len(old_media)] == old_media
    anchor = int.from_bytes(_atom(movie, b"stco", 1 if wide else 2)[8:])
    assert anchor == offset + len(old_media)
    assert movie[anchor : anchor + 9] == words(9, 1) + b"\xff"
    for res, data in ((plan.still, image), (plan.movie, movie)):
        assert res.sha256() == hashlib.sha256(data).hexdigest()
        assert res.length == len(data)
        assert all(len(chunk) <= 3 for chunk in res.chunks(3))
        assert b"".join(res.chunks()) == data
    assert [p.name for p in tmp_path.iterdir()] == ["motion.jpg"]
    assert (tmp_path / "motion.jpg").read_bytes() == source
    again = _plan(tmp_path, source)
    assert again.identifier == plan.identifier
    assert again.still.sha256() == hashlib.sha256(image).hexdigest()
    assert again.movie.sha256() == hashlib.sha256(movie).hexdigest()


def test_orientation_and_inferred_anchor(tmp_path):
    tiff = b"II" + struct.pack("<HIHHHIII", 42, 8, 1, 0x112, 3, 1, 6, 0)
    data = motion_jpeg(exif=app(0xE1, b"Exif\0\0" + tiff))
    plan = _plan(tmp_path, data, None)
    assert plan.inferred and plan.still_time_us == 500_000
    assert _read_exif(b"".join(plan.still.chunks()))[0][0x112] == (3, 1, 6)
    (tmp_path / "motion.jpg").write_bytes(b"changed")
    with pytest.raises(LivePhotoError):
        plan.movie.sha256()


def test_audio_output_and_hevc_sample_description(tmp_path):
    data = motion_jpeg(audio=True, fast_start=True, hevc=True)
    movie = b"".join(_plan(tmp_path, data).movie.chunks())
    assert _atom(movie, b"hvcC") == _atom(data, b"hvcC")
    assert _atom(movie, b"mp4a") == _atom(data, b"mp4a")
    for track in (1, 2):
        offset = int.from_bytes(_atom(movie, b"stco", track)[8:])
        expected = _atom(data, b"mdat", track)
        assert movie[offset : offset + len(expected)] == expected


@pytest.mark.parametrize("gib", [5, 50])
def test_virtual_movie_never_reads_mdat_while_planning(gib):
    # A large payload is neither allocated nor read. Both destination positions use co64.
    data = synthetic_mp4(co64=True)
    ftyp = atom(b"ftyp", _atom(data, b"ftyp"))
    size = gib * 1024**3
    front = ftyp + struct.pack(">I4sQ", 1, b"mdat", size + 16)
    tail = bytearray(atom(b"moov", _atom(data, b"moov")))
    struct.pack_into(">Q", tail, tail.index(b"co64") + 12, len(front))

    class Virtual(io.BytesIO):
        def seek(self, offset, whence=0):
            assert not whence
            if offset < len(front):
                return super().seek(offset)
            assert offset >= len(front) + size
            return super().seek(offset - size)

        def read(self, amount=-1):
            assert 0 < amount <= len(tail)
            return super().read(amount)

    with Virtual(front + tail) as stream:
        parts, _ = movie_parts(stream, 0, len(front) + size + len(tail), str(UUID(int=1)), None)
    assert parts[2] == (len(front), size)
    output_header_length = len(parts[0]) + len(parts[1])
    assert int.from_bytes(_atom(parts[-1], b"co64")[8:]) == output_header_length
    assert int.from_bytes(_atom(parts[-1], b"co64", 2)[8:]) == output_header_length + size


def test_refuse_inconsistent_metadata(tmp_path):
    base = motion_jpeg()
    offset = base.index(b"stco") + 12
    bad_offset = base[:offset] + words(0) + base[offset + 4 :]
    for source, stamp in [
        (bad_offset, 0),
        (motion_jpeg(codec=b"vp09"), 0),
        (base, 1_000_000),
        (base, -5),
        (base.replace(b"\xff\xd9", b"\xff\x00"), 0),
        (motion_jpeg(exif=app(0xE1, b"Exif\0\0II*\0")), 0),
    ]:
        with pytest.raises(LivePhotoError):
            _plan(tmp_path, source, stamp)


def test_heic_keeps_compressed_extents_and_relocates_exif(tmp_path):
    # Only item addressing is under test here. Pixel payload is an opaque test marker.
    ftyp = atom(b"ftyp", b"heic", words(0), b"mif1heic")
    tile = bytes(range(41))
    exif = words(6) + b"Exif\0\0II*\0\x08\0\0\0" + bytes(6)
    movie = synthetic_mp4()
    xml = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        f'<item Semantic="MotionPhoto" Mime="video/mp4" Length="{len(movie)}"/>'
        "</x:xmpmeta>"
    ).encode()
    iinf = atom(
        b"iinf",
        words(0),
        b"\0\3",
        atom(b"infe", words(2 << 24, 1 << 16), b"hvc1\0"),
        atom(b"infe", words(2 << 24, 2 << 16), b"Exif\0"),
        atom(b"infe", words(2 << 24, 3 << 16), b"mime\0application/rdf+xml\0"),
    )

    def meta(offset):
        entries = []
        for index, payload in enumerate((tile, exif, xml), 1):
            entries.append(struct.pack(">3HII", index, 0, 1, offset, len(payload)))
            offset += len(payload)
        iloc = atom(b"iloc", words(0), b"\x44\0\0\3", *entries)
        return atom(b"meta", words(0), iinf, iloc)

    base = len(ftyp) + len(meta(0)) + 8
    data = ftyp + meta(base) + atom(b"mdat", tile, exif, xml) + atom(b"mpvd", movie)
    path = tmp_path / "test.heic"
    path.write_bytes(data)
    probe = probe_media(path, len(data))
    assert probe.motion == (len(data) - len(movie), len(movie))
    plan = plan_live_photo(path, probe.motion, source_sha256=hashlib.sha256(data).hexdigest())
    still = b"".join(plan.still.chunks())
    assert plan.still.suffix == ".heic" and not still.endswith(movie)
    assert still[base : base + len(tile)] == tile
    iloc = _atom(still, b"iloc")
    addr, length = struct.unpack_from(">II", iloc, 8 + 14 + 6)
    note = still[addr : addr + length]
    assert note.startswith(exif[:10]) and plan.identifier.encode() in note
    addr, length = struct.unpack_from(">II", iloc, 8 + 28 + 6)
    assert b"MotionPhoto" not in still[addr : addr + length]
    assert path.read_bytes() == data


@pytest.mark.skipif(os.name != "nt", reason="Windows image decoder")
def test_decode_still_on_windows(tmp_path):
    plan = _plan(tmp_path, motion_jpeg())
    # Decode a generated JPEG with the native Windows platform, without a media file.
    script = """
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Drawing
    $data = [System.IO.MemoryStream]::new()
    [Console]::OpenStandardInput().CopyTo($data)
    $data.Position = 0
    $bitmap = [System.Drawing.Bitmap]::new($data)
    try {
        if ($bitmap.Width -ne 8 -or $bitmap.Height -ne 8) { throw 'Wrong dimensions' }
        if ($bitmap.GetPixel(1, 1).R -ne 128) { throw 'Wrong pixel' }
    } finally {
        $bitmap.Dispose()
        $data.Dispose()
    }
    """
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        input=b"".join(plan.still.chunks()),
        capture_output=True,
        timeout=15,
    )
    assert not result.returncode, result.stderr


@pytest.mark.skipif(not os.getenv("LLLARGE_TEST_FFMPEG"), reason="Optional local FFmpeg")
def test_decode_with_existing_ffmpeg(tmp_path):
    for fast in (True, False):
        plan = _plan(tmp_path, motion_jpeg(fast_start=fast, audio=True))
        result = subprocess.run(
            [
                os.environ["LLLARGE_TEST_FFMPEG"],
                "-nostdin",
                "-hide_banner",
                "-xerror",
                "-i",
                "pipe:0",
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c:a",
                "aac",
                "-f",
                "null",
                "-",
            ],
            input=b"".join(plan.movie.chunks()),
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert b"frame=" in result.stderr
        assert b"Audio: aac" in result.stderr
        assert plan.identifier.encode() in result.stderr

"""Synthetic JPEG and MP4 generator for unit and packaged Windows checks."""

import struct


def atom(kind, *payload):
    body = b"".join(payload)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def words(*numbers):
    return struct.pack(f">{len(numbers)}I", *numbers)


def app(kind, payload):
    return b"\xff" + bytes([kind]) + struct.pack(">H", len(payload) + 2) + payload


def _jpeg():
    # One 8x8 grey block. Both Huffman tables have a single one-bit zero code.
    return (
        app(0xDB, bytes(1) + bytes([1]) * 64)
        + app(0xC0, bytes([8, 0, 8, 0, 8, 1, 1, 17, 0]))
        + app(0xC4, b"\x00\x01" + bytes(16) + b"\x10\x01" + bytes(16))
        + app(0xDA, bytes([1, 1, 0, 0, 63, 0]))
        + b"\x3f\xff\xd9"
    )


def _bits(bits):
    bits += "0" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


def _avc():
    # Baseline profile SPS/PPS, 16 x 16 picture, a single I_PCM macroblock (grey).
    sps = b"\x67\x42\xc0\x0a" + _bits("1" * 4 + "010" + "01111001")
    pps = b"\x68" + _bits("11001110001110001")
    config = (
        b"\x01"
        + sps[1:4]
        + b"\xff\xe1"
        + struct.pack(">H", len(sps))
        + sps
        + b"\x01"
        + struct.pack(">H", len(pps))
        + pps
    )
    start = "10111" + "0000" + "1" + "0000" + "00" + "1" + "000011010"
    frame = b"\x65" + _bits(start) + bytes([128]) * 384 + b"\x80"
    return atom(b"avcC", config), words(len(frame)) + frame


def synthetic_mp4(*, fast_start=False, co64=False, codec=b"avc1", version=0, audio=False):
    ftyp = atom(b"ftyp", b"isom", words(512), b"isomavc1")
    config, frame = _avc()
    if codec == b"hvc1":
        # The HEVC branch is a structural fixture. Only AVC carries decodable pixels.
        config, frame = atom(b"hvcC", b"\x01" + bytes(22)), words(3) + b"\x26\x01\x80"
    mdat = atom(b"mdat", frame)
    silent = bytes.fromhex("21 10 04 60 8c 1c")
    second = atom(b"free", bytes(4)) + atom(b"mdat", silent) if audio else b""
    identity = words(65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
    dates = bytes(8 if not version else 16)
    prefix = words(version << 24) + dates
    duration = (1000).to_bytes(4 if not version else 8, "big")
    mvhd = atom(
        b"mvhd",
        prefix,
        words(1000),
        duration,
        words(65536, 1 << 24),
        bytes(8),
        identity,
        bytes(24),
        words(4),
    )
    tkhd = atom(
        b"tkhd",
        words((version << 24) | 7),
        dates,
        words(3, 0),
        duration,
        bytes(16),
        identity,
        words(16 << 16, 16 << 16),
    )
    mdhd = atom(b"mdhd", prefix, words(1000), duration, words(0x55C40000))
    hdlr = atom(b"hdlr", bytes(8), b"vide", bytes(12), b"Video\0")
    dinf = atom(b"dinf", atom(b"dref", words(0, 1), atom(b"url ", words(1))))
    entry = atom(
        codec,
        bytes(6),
        b"\0\1",
        bytes(16),
        struct.pack(">2H", 16, 16),
        words(72 << 16, 72 << 16, 0),
        b"\0\1",
        bytes(32),
        b"\0\x18\xff\xff",
        config,
    )

    def sound(offset):
        # One silent stereo AAC-LC frame at 44.1 kHz, stored in a separate mdat.
        decoder = bytes.fromhex(
            "03 19 00 02 00 04 11 40 15 00 00 00 00 01 f4 00 00 01 f4 00 05 02 12 10 06 01 02"
        )
        sample = atom(
            b"mp4a",
            words(0, 1, 0, 0, (2 << 16) + 16, 0, 44100 << 16),
            atom(b"esds", words(0), decoder),
        )
        table = atom(
            b"stbl",
            atom(b"stsd", words(0, 1), sample),
            atom(b"stts", words(0, 1, 1, 1024)),
            atom(b"stsc", words(0, 1, 1, 1, 1)),
            atom(b"stsz", words(0, len(silent), 1)),
            atom(b"stco", words(0, 1, offset)),
        )
        media = atom(
            b"mdia",
            atom(b"mdhd", words(0, 0, 0, 44100, 1024, 0x55C40000)),
            atom(b"hdlr", bytes(8), b"soun", bytes(12), b"Sound\0"),
            atom(b"minf", atom(b"smhd", bytes(8)), dinf, table),
        )
        header = atom(
            b"tkhd", words(7, 0, 0, 2, 0, 24), bytes(12), words(1 << 24), identity, bytes(8)
        )
        return atom(b"trak", header, media)

    def movie(offset):
        chunks = (
            atom(b"co64", words(0, 1), struct.pack(">Q", offset))
            if co64
            else atom(b"stco", words(0, 1, offset))
        )
        stbl = atom(
            b"stbl",
            atom(b"stsd", words(0, 1), entry),
            atom(b"stts", words(0, 1, 1, 1000)),
            atom(b"stsc", words(0, 1, 1, 1, 1)),
            atom(b"stsz", words(0, len(frame), 1)),
            chunks,
        )
        minf = atom(b"minf", atom(b"vmhd", words(1, 0, 0)), dinf, stbl)
        track = atom(b"trak", tkhd, atom(b"mdia", mdhd, hdlr, minf))
        extra = sound(offset + len(mdat) + 12) if audio else b""
        return atom(b"moov", mvhd, track, extra)

    offset = len(ftyp) + 8
    if fast_start:
        return ftyp + movie(offset + len(movie(0))) + mdat + second
    return ftyp + mdat + second + movie(offset)


def motion_jpeg(*, hevc=False, exif=b"", **video):
    if hevc:
        video["codec"] = b"hvc1"
    movie = synthetic_mp4(**video)
    xml = (
        '<x xmlns:Item="urn:item" MotionPhotoPresentationTimestampUs="500000">'
        '<Item:Item Item:Semantic="Primary" Item:Mime="image/jpeg"/>'
        f'<Item:Item Item:Semantic="MotionPhoto" Item:Mime="video/mp4" Item:Length="{len(movie)}"/>'
        "</x>"
    )
    note = app(0xE1, b"http://ns.adobe.com/xap/1.0/\0" + xml.encode())
    return b"\xff\xd8" + exif + note + _jpeg() + movie

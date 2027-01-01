"""Offline opt-in probes. Excludes upload, SQLite, full SHA-256 and filesystem throughput."""

import io
import os
import struct
import time
import tracemalloc
from pathlib import Path

import pytest

from lllarge.scanner.smart_media import probe_media
from lllarge.scanner.smart_switch import ScanCancelled, scan_smart_switch

pytestmark = pytest.mark.skipif(os.getenv("LLLARGE_BENCHMARK") != "1", reason="Opt-in benchmark")


def _measure(label, run):
    # Memory tracing materially changes CPU time, so measure each on its own pass.
    for phase in ("first", "repeat"):
        start = time.perf_counter()
        cpu = time.process_time()
        run()
        elapsed, used = time.perf_counter() - start, time.process_time() - cpu
        print(f"{label} {phase}: elapsed={elapsed:.4f}s cpu={used:.4f}s")
    tracemalloc.start()
    try:
        run()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(f"{label} traced Python peak={peak} bytes")
    return peak


def test_streamed_manifest_100k(tmp_path):
    directory = tmp_path / "Photo"
    index = directory / "SmartSwitch/tmp/PHOTO/PHOTO_INFO.json"
    index.parent.mkdir(parents=True)
    with index.open("w", encoding="utf-8") as fp:
        fp.write('{"categoryType":"PHOTO","count":100000,"files":[')
        for i in range(100_000):
            name = f"IMG_{i}.jpg"
            if i:
                fp.write(",")
            fp.write(
                '{"FilePath":"/mnt/sdcard/DCIM/Camera/'
                + name
                + '","FileName":"'
                + name
                + '","Length":4,"Taken":1577836800123,"is_favorite":false}'
            )
        fp.write("]}")
    image = directory / "DCIM/Camera/IMG_99999.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"\xff\xd8\xff\xd9")

    def run():
        result = scan_smart_switch([tmp_path], {})
        assert result.backups[0]["missing_files"] == 99_999
        assert [f.path for f in result.files] == [image]
        assert result.files[0].date_source == "taken"

    print(f"\n100000-row index size={index.stat().st_size} bytes, one actual file")
    assert _measure("manifest", run) < 4 * 1024**2
    requests = 0
    stopped = 0

    def cancel():
        nonlocal requests, stopped
        requests += 1
        if requests < 2000:
            return False
        stopped = time.perf_counter()
        return True

    with pytest.raises(ScanCancelled):
        scan_smart_switch([tmp_path], {}, should_stop=cancel)
    elapsed = time.perf_counter() - stopped
    print(f"manifest cancel elapsed={elapsed:.6f}s")
    assert elapsed < 1


def _movie_cost(monkeypatch, gib):
    mdat = gib * 1024**3
    head = struct.pack(">I4s4sI", 16, b"ftyp", b"isom", 0)
    head += struct.pack(">I4sQ", 1, b"mdat", mdat)
    tail = struct.pack(">I4sI4sIQ", 28, b"moov", 20, b"mvhd", 1 << 24, 3_660_681_600)
    size = 16 + mdat + len(tail)
    count = 0

    class VirtualMovie(io.BytesIO):
        def seek(self, offset, whence=0):
            assert not whence
            if offset >= 16 + mdat:
                return super().seek(offset - mdat + 16)
            assert offset < len(head)
            return super().seek(offset)

        def read(self, size=-1):
            nonlocal count
            assert 0 <= size <= 32
            count += size
            return super().read(size)

    def open_virtual(self, mode):
        assert mode == "rb"
        return VirtualMovie(head + tail)

    def run():
        nonlocal count
        count = 0
        for _ in range(1000):
            info = probe_media(Path("virtual.mp4"), size)
            assert info.date.year == 2020
        assert count <= 128_000

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", open_virtual)
        peak = _measure(f"1000 x {gib} GiB", run)
    print(f"{gib} GiB metadata bytes requested per probe={count // 1000}")
    return peak


def test_movie_probe_cost(monkeypatch):
    peaks = [_movie_cost(monkeypatch, gib) for gib in (5, 50)]
    assert abs(peaks[1] - peaks[0]) <= 8 * 1024**2

"""Exercise upload streaming with a memory-only HTTP adapter and virtual time."""

import hashlib
from pathlib import Path
from types import SimpleNamespace

import requests

from lllarge.backends.bandwidth import BandwidthLimiter
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.upload_stream import UPLOAD_BLOCK
from lllarge.engine.progress import TransferProgress


def test_workers_share_one_byte_budget():
    now = [5.0]
    limiter = BandwidthLimiter(clock=lambda: now[0])
    limiter.configure(1)
    assert limiter.reserve(256 * 1024) == 0.25
    assert limiter.reserve(256 * 1024) == 0.50
    now[0] += 0.125
    assert limiter.reserve(128 * 1024) == 0.50
    now[0] += 5
    assert limiter.reserve(1024 * 1024) == 1
    limiter.configure(None)
    assert limiter.reserve(1024 * 1024) == 0


async def test_paced_upload_stream_and_callbacks(tmp_path: Path, monkeypatch):
    source = tmp_path / "sample.mov"
    payload = bytes(range(256)) * 1024 + b"final"
    source.write_bytes(payload)
    sent = hashlib.sha256()
    chunks = []
    progress = []
    reserved = []
    rates = TransferProgress(0)
    rates.begin(1, source.name, len(payload), 0)

    def observe(done, total):
        progress.append(done)
        # Virtual connection at 0.5 MiB/s, including the duplicate final callback.
        rates.update(1, done, total, 0, sum(reserved) / 524288)

    class Sink(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            assert int(request.headers["Content-Length"]) == len(payload)
            while block := request.body.read(1024 * 1024):
                chunks.append(len(block))
                sent.update(block)
            response = requests.Response()
            response.status_code = 200
            response._content = b""
            return response

        def close(self):
            pass

    with requests.Session() as session:
        session.trust_env = False
        session.mount("https://", Sink())

        def upload(path):
            with Path(path).open("rb") as stream:
                session.post("https://upload.invalid/example", data=stream)
            return SimpleNamespace(id="id", size=len(payload))

        backend = ICloudPhotosBackend(tmp_path / "session")
        backend._api = SimpleNamespace(
            requires_2fa=False,
            is_trusted_session=True,
            photos=SimpleNamespace(session=session, upload=upload),
        )
        monkeypatch.setattr(backend.bandwidth, "wait", reserved.append)
        result = await backend.upload_file(source, on_progress=observe)
    assert result.remote_size_bytes == len(payload)
    assert sent.digest() == hashlib.sha256(payload).digest()
    assert reserved == chunks == [UPLOAD_BLOCK] * 4 + [5]
    assert progress[0] == 0 and progress[1] == UPLOAD_BLOCK and progress[-1] == len(payload)
    sample = rates.snapshot(len(payload) / 524288)
    assert sample["speed_bps"] == sample["average_bps"] == 524288
    assert sample["transfers"][0]["speed_bps"] == 524288
    assert source.read_bytes() == payload


async def test_virtual_multi_gib_download(tmp_path: Path, monkeypatch):
    """Generate over 3 GiB of virtual traffic using one repeated block and a counting sink."""
    total = 3 * 1024**3 + 17
    sizes = {"read": 0, "written": 0, "paced": 0}

    class Response:
        status_code = 200
        headers = {"Content-Length": str(total)}

        def iter_content(self, chunk_size):
            assert 0 < chunk_size <= 64 * 1024
            block = b"x" * chunk_size
            while sizes["read"] < total:
                assert sizes["read"] == sizes["written"]
                data = block[: min(chunk_size, total - sizes["read"])]
                sizes["read"] += len(data)
                yield data

        def close(self):
            pass

    class CountingSink:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def write(self, data):
            assert len(data) <= 64 * 1024
            sizes["written"] += len(data)
            assert sizes["written"] == sizes["paced"]

    def charge(n):
        sizes["paced"] += n

    def get(url, **kwargs):
        assert kwargs["stream"] is True
        return Response()

    asset = SimpleNamespace(
        id="virtual",
        size=total,
        filename="large.mov",
        download_url=lambda version: "https://mock.icloud-content.com/data",
    )
    backend = ICloudPhotosBackend(tmp_path / "session")
    backend._api = SimpleNamespace(
        requires_2fa=False,
        is_trusted_session=True,
        photos=SimpleNamespace(session=SimpleNamespace(get=get), all=[asset]),
    )
    monkeypatch.setattr(backend.bandwidth, "wait", charge)
    monkeypatch.setattr(
        "lllarge.backends.icloud_photos.open", lambda *a: CountingSink(), raising=False
    )
    assert await backend.download_asset("virtual", tmp_path / "virtual.part") == total
    assert sizes == {"read": total, "written": total, "paced": total}
    assert not (tmp_path / "virtual.part").exists()

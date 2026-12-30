"""Opt-in crash test. Set LLLARGE_STRESS=1 and run pytest -s tests/test_stress.py."""

import asyncio
import ctypes
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lllarge.backends.mock import FaultRule, MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.models import RemoteAsset
from lllarge.scanner.catalog import refresh_catalog
from lllarge.scanner.discovery import prepare_catalog, run_download_dry_run, run_upload_dry_run


def memory(label):
    if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8:
        return
    c = (ctypes.c_uint64 * 10)()
    c[0] = ctypes.sizeof(c)
    assert ctypes.windll.psapi.GetProcessMemoryInfo(
        ctypes.c_void_p(-1), ctypes.byref(c), ctypes.sizeof(c)
    )
    print(
        label,
        "peakRSS/currentRSS/privateMiB",
        *(round(c[x] / 1048576, 1) for x in (1, 2, 9)),
        flush=True,
    )


async def run():
    root = Path(sys.argv[1])
    mode = sys.argv[2]
    db = StateStore(root / "synthetic.sqlite")
    parallel = int(sys.argv[3])
    settings = UserSettings(concurrency=parallel, prevent_sleep=False)
    be = MockFaultInjectionBackend(authenticated=True)
    engine = TransferEngine(store=db, backend=be, events=EventBus(), settings=settings)
    memory(mode)
    if mode == "crash":
        job, summary = run_upload_dry_run(
            store=db, sources=[root / "src"], service="mock", settings=settings
        )
        print("scan", summary.discovered_files, summary.to_transfer_count, flush=True)
        assert summary.to_transfer_count == 14000
        memory("scanned")
    else:
        recovered = db.recover_interrupted_jobs()
        job = db.list_jobs()[0]
        print("restored", recovered, job.status, job.completed_items, job.queued_items, flush=True)
        assert job.status == "paused"
        if mode == "pause":
            assert (recovered, job.completed_items) == (parallel, 5000 - parallel)
        else:
            assert recovered == 0 and 9000 <= job.completed_items < 9000 + parallel
        # Rehydrate server receipts independently of the application's SQLite checkpoints.
        with (root / "received").open(encoding="ascii") as receipts:
            for line in receipts:
                asset = RemoteAsset.model_validate_json(line)
                be.remote_assets[asset.remote_asset_id] = asset
    original = be.upload_file
    gate, release = asyncio.Event(), asyncio.Event()
    with (root / "received").open("a", encoding="ascii") as sink:

        async def upload(p, **kw):
            await asyncio.sleep(0)
            result = await original(p, **kw)
            sink.write(be.remote_assets[result.remote_asset_id].model_dump_json() + "\n")
            n = len(be.upload_calls)
            if n % 2000 == 0:
                memory(str(n))
            if mode == "crash" and n > 5000 - parallel:
                if n == 5000:
                    sink.flush()
                    memory("before forced exit")
                    os._exit(57)
                # Simultaneous server receipts, none committed by the client yet.
                await release.wait()
            if mode == "pause" and n >= 4000:
                gate.set()
                await release.wait()
            return result

        be.upload_file = upload
        await engine.start_job(job.id)
        if mode == "pause":
            await asyncio.wait_for(gate.wait(), 180)
            paused = asyncio.create_task(engine.pause_all())
            await asyncio.sleep(0)
            assert not paused.done()
            release.set()
            await paused
        await engine.wait_job(job.id, timeout=180)
    info = db.get_job(job.id)
    print(
        "result",
        info.status,
        info.completed_items,
        info.queued_items,
        info.failed_items,
        flush=True,
    )
    assert info.status == ("paused" if mode == "pause" else "completed")
    if mode == "finish":
        assert info.completed_items == 14000 and not info.failed_items
    await engine.shutdown()
    db.close()
    memory("end")


@pytest.mark.skipif(os.getenv("LLLARGE_STRESS") != "1", reason="opt-in 14k subprocess test")
@pytest.mark.parametrize("parallel", [1, 2])
def test_crash_pause_resume(tmp_path: Path, parallel: int):
    root = tmp_path
    src = root / "src"
    src.mkdir()

    def snapshot():
        return {
            p.name: (hashlib.sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns)
            for p in src.iterdir()
        }

    for i in range(14000):
        p = src / (f"demo{i:05d}." + ("mov" if i % 5 == 0 else "jpg"))
        p.write_bytes(i.to_bytes(4, "little") * 256)
    before = snapshot()
    assert len(before) == 14000
    for mode in ("crash", "pause", "finish"):
        proc = subprocess.run(
            [sys.executable, __file__, str(root), mode, str(parallel)], timeout=330
        )
        assert proc.returncode == (57 if mode == "crash" else 0), proc.returncode
    assert before == snapshot()
    with (root / "received").open(encoding="ascii") as receipts:
        sent = [RemoteAsset.model_validate_json(line) for line in receipts]
    assert len(sent) == len(before)
    assert {a.filename: a.checksum for a in sent} == {k: v[0].hex() for k, v in before.items()}
    print("Verified 14000 unchanged sources, 14000 receipts, zero repeats")


@pytest.mark.skipif(os.getenv("LLLARGE_STRESS") != "1", reason="opt-in parallel round trip")
async def test_auto_round_trip(tmp_path: Path):
    source, target = tmp_path / "synthetic", tmp_path / "copies"
    source.mkdir()
    target.mkdir()
    expected = {}
    extra = [tmp_path / "z-archive", tmp_path / "z-backup"]
    for folder in extra:
        folder.mkdir()
    for i in range(14000):
        path = source / f"demo{i:05d}.jpg"
        data = i.to_bytes(4, "little") * 256
        path.write_bytes(data)
        expected[path.name] = (hashlib.sha256(data).digest(), path.stat().st_mtime_ns)
        if i < 1400:
            (extra[i % 2] / f"copy{i:05d}.jpg").write_bytes(data)

    db = StateStore(tmp_path / "parallel.sqlite")
    be = MockFaultInjectionBackend(transfer_delay=0.003)
    be.add_fault("demo02001.jpg", FaultRule(error_type="rate_limit", retry_after=0.1))
    be.add_fault("demo05501.jpg", FaultRule(error_type="transient"))
    settings = UserSettings(prevent_sleep=False)
    engine = TransferEngine(
        store=db, backend=be, settings=settings, events=EventBus(), base_backoff_sec=0.05
    )

    async def transfer(job, operation):
        limits = []
        active = peak = 0
        original = getattr(be, operation)

        async def measured(*args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            limit = engine.get_runtime_stats(job.id)["transfer_limit"]
            if not limits or limits[-1] != limit:
                limits.append(limit)
            try:
                return await original(*args, **kwargs)
            finally:
                active -= 1

        setattr(be, operation, measured)
        await engine.start_job(job.id)
        await engine.wait_job(job.id, timeout=600)
        info = db.get_job(job.id)
        print(operation, "completed", info.completed_items, "peak", peak, "limits", limits)
        memory(operation)
        expected_count = 12600 if operation == "upload_file" else 14000
        assert info.completed_items == expected_count and not info.failed_items
        assert 2 <= peak <= 6 and active == 0
        return limits

    try:
        # A renamed copy of every tenth original is already in the mock library.
        for i in range(0, 14000, 10):
            be.seed_remote_asset(
                asset_id=f"cloud-{i}",
                filename=f"cloud{i:05d}.jpg",
                payload=i.to_bytes(4, "little") * 256,
            )
        sources = [source, *extra]
        prepared = prepare_catalog(sources, settings)
        assert await refresh_catalog(db, be, "test", prepared[1]) == 1400
        upload, plan = run_upload_dry_run(
            store=db,
            sources=sources,
            settings=settings,
            service="mock",
            prepared=prepared,
        )
        assert plan.discovered_files == 15400 and plan.in_batch_duplicate_files == 1400
        assert plan.remote_duplicate_count == 1400 and not be.hash_calls
        assert plan.to_transfer_count == 12600 and plan.to_transfer_bytes == 12600 * 1024
        print("15400 files, 1400 local copies, 1400 cloud copies, 12600 new")
        limits = await transfer(upload, "upload_file")
        assert 1 in limits and len(be.upload_calls) == 12602
        assert len(be.remote_assets) == len(expected) == 14000
        assert len(set(be.upload_calls)) == 12600
        db.upsert_remote_assets("mock", list(be.remote_assets.values()))
        download, _ = run_download_dry_run(
            store=db, target_dir=target, settings=settings, service="mock"
        )
        await transfer(download, "download_asset")
        assert len(be.download_calls) == len(set(be.download_calls)) == 14000
        assert {
            p.name.replace("cloud", "demo"): hashlib.sha256(p.read_bytes()).digest()
            for p in target.iterdir()
        } == {name: entry[0] for name, entry in expected.items()}
        assert {
            p.name: (hashlib.sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns)
            for p in source.iterdir()
        } == expected
        for i in range(1400):
            path = extra[i % 2] / f"copy{i:05d}.jpg"
            assert path.read_bytes() == i.to_bytes(4, "little") * 256
        assert len(list(target.iterdir())) == 14000
        print("Verified 15400 originals and 14000 copies, no extra files or duplicate assets")
    finally:
        await engine.shutdown()
        db.close()


if __name__ == "__main__":
    asyncio.run(run())

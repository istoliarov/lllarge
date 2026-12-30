"""Offline copy safety checks, with synthetic files confined to tmp_path."""

import os
from datetime import datetime
from pathlib import Path

import pytest

from lllarge.backends.mock import FaultRule, MockFaultInjectionBackend
from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.scanner.discovery import run_download_dry_run, run_upload_dry_run


async def _run(store: StateStore, backend: MockFaultInjectionBackend, job_id: str):
    engine = TransferEngine(
        store=store,
        backend=backend,
        events=EventBus(),
        settings=UserSettings(prevent_sleep=False),
        base_backoff_sec=0.01,
    )
    await engine.start_job(job_id)
    await engine.wait_job(job_id, timeout=5)
    return store.get_job(job_id)


async def test_multiple_archives_share_live_components_only_once(store, tmp_path):
    files = {
        "a/frame.jpg": b"still",
        "a/clip.mov": b"video",
        "b/one.heic": b"still",
        "b/one.mov": b"video",
        "c/two.heic": b"still",
        "c/two.mov": b"video",
        "d/three.heic": b"still",
        "d/three.mov": b"different",
        "e/four.heic": b"other",
        "e/four.mov": b"video",
    }
    for name, payload in files.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(payload)
    unique = set(files.values())
    quota = sum(map(len, unique))
    backend = MockFaultInjectionBackend()
    job, plan = run_upload_dry_run(
        store=store,
        sources=[tmp_path / d for d in "abcde"],
        service="mock",
        settings=UserSettings(),
        quota_available_bytes=quota,
    )
    assert plan.discovered_files == 10 and plan.in_batch_duplicate_files == 6
    assert plan.live_pairs_to_transfer == 1 and plan.to_transfer_count == 3
    assert plan.quota_sufficient and plan.to_transfer_bytes == quota
    assert plan.in_batch_duplicate_bytes + quota == plan.discovered_bytes
    assert not backend.upload_calls
    result = await _run(store, backend, job.id)
    assert result.completed_items == 3 and not result.failed_items
    assert len(backend.upload_calls) == len(unique)
    assert set(backend.remote_payloads.values()) == unique
    assert {name: (tmp_path / name).read_bytes() for name in files} == files


def test_multi_source_refreshes_cached_hashes_and_requires_every_root(store, tmp_path):
    paths = [tmp_path / name for name in ("left.jpg", "right.jpg")]
    for path in paths:
        path.write_bytes(b"same")

    def scan(sources):
        return run_upload_dry_run(
            store=store,
            sources=sources,
            settings=UserSettings(),
            service="mock",
        )[1]

    assert scan(paths).in_batch_duplicate_files == 1
    stamp = paths[1].stat().st_mtime_ns
    paths[1].write_bytes(b"diff")
    os.utime(paths[1], ns=(stamp, stamp))
    assert scan(paths).to_transfer_count == 2
    with pytest.raises(FileNotFoundError):
        scan([*paths, tmp_path / "offline"])


@pytest.mark.parametrize("kind", ["valid", "corrupt", "opaque", "foreign"])
async def test_complete_part_after_crash(store, tmp_path, kind):
    backend = MockFaultInjectionBackend()
    dest = tmp_path / "demo.mov"
    asset = backend.seed_remote_asset(asset_id="demo", filename=dest.name, payload=b"data")
    if kind == "opaque":
        asset.checksum = "opaque"
    store.upsert_remote_assets("mock", [asset])
    job, _ = run_download_dry_run(
        store=store, service="mock", target_dir=tmp_path, settings=UserSettings()
    )
    item = store.get_next_runnable_item(job.id)
    part = tmp_path / "demo.mov.lllarge.part"
    part.write_bytes(b"data" if kind == "valid" else b"junk")
    st = part.stat()
    if kind != "foreign":
        store.remember_download_part(item.id, f"{st.st_dev}:{st.st_ino}")
    store.update_item_status(item.id, "in_progress")
    store.recover_interrupted_jobs()
    result = await _run(store, backend, job.id)
    if kind == "foreign":
        assert not dest.exists() and part.read_bytes() == b"junk"
        assert result.failed_items == 1 and not backend.download_calls
    else:
        assert result.completed_items == 1 and dest.read_bytes() == b"data"
        assert backend.download_calls == ([] if kind == "valid" else [("demo", 0)])


async def test_changed_during_upload_cannot_poison_dedup(store, tmp_path):
    source = tmp_path / "demo.jpg"
    source.write_bytes(b"before")

    class ChangingSource(MockFaultInjectionBackend):
        async def upload_file(self, path, **kwargs):
            path.write_bytes(b"edited")
            os.utime(path, (1234567890, 1234567890))
            receipt = await super().upload_file(path, **kwargs)
            receipt.remote_checksum = None
            return receipt

    job, _ = run_upload_dry_run(
        store=store, service="mock", sources=[source], settings=UserSettings()
    )
    result = await _run(store, ChangingSource(), job.id)
    assert result.failed_items == 1 and result.completed_items == 0
    assert store.list_items(job.id).items[0].upload_uncertain


async def test_overlapping_sources_upload_one_live_photo(store: StateStore, tmp_path: Path):
    folder = tmp_path / "album"
    folder.mkdir()
    still, video = folder / "sample.heic", folder / "sample.mov"
    still.write_bytes(b"frame")
    video.write_bytes(b"movie")
    backend = MockFaultInjectionBackend()
    job, summary = run_upload_dry_run(
        store=store, sources=[folder, still], service="mock", settings=UserSettings()
    )
    result = await _run(store, backend, job.id)
    assert summary.discovered_files == 2
    assert summary.live_photo_pairs == summary.to_transfer_count == result.completed_items == 1
    assert backend.upload_calls == [still.name, video.name]
    assert (still.read_bytes(), video.read_bytes()) == (b"frame", b"movie")


async def test_destination_created_at_publication_survives(
    store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = MockFaultInjectionBackend()
    dest = tmp_path / "sample.jpg"
    part = tmp_path / "sample.jpg.lllarge.part"
    asset = backend.seed_remote_asset(asset_id="sample", filename=dest.name, payload=b"copy")
    store.upsert_remote_assets("mock", [asset])
    job, _ = run_download_dry_run(
        store=store, service="mock", target_dir=tmp_path, settings=UserSettings()
    )

    def race(operation):
        def intercept(src, dst, *args, **kwargs):
            if Path(dst) == dest:
                # Another program writes after the last existence check.
                with dest.open("xb") as other:
                    other.write(b"existing")
            return operation(src, dst, *args, **kwargs)

        return intercept

    for name in ("replace", "rename", "link"):
        monkeypatch.setattr(os, name, race(getattr(os, name)))
    result = await _run(store, backend, job.id)
    assert dest.read_bytes() == b"existing"
    assert part.read_bytes() == b"copy"
    assert result.failed_items == 1
    assert not list(tmp_path.glob(".lllarge-*"))


async def test_part_linked_during_download_is_not_published(store: StateStore, tmp_path: Path):
    external = tmp_path / "other.jpg"

    class LinkedPartBackend(MockFaultInjectionBackend):
        async def download_asset(self, remote_asset_id, part_target_path, **kwargs):
            written = await super().download_asset(remote_asset_id, part_target_path, **kwargs)
            os.link(part_target_path, external)
            return written

    backend = LinkedPartBackend()
    dest = tmp_path / "sample.jpg"
    asset = backend.seed_remote_asset(asset_id="sample", filename=dest.name, payload=b"copy")
    asset.checksum = "version-1"
    store.upsert_remote_assets("mock", [asset])
    job, _ = run_download_dry_run(
        store=store, service="mock", target_dir=tmp_path, settings=UserSettings()
    )
    result = await _run(store, backend, job.id)
    assert external.read_bytes() == b"copy"
    assert not dest.exists()
    assert result.failed_items == 1
    assert store.resource_hash("mock", None, asset, "file") is None


async def test_part_swapped_after_check_is_returned_unchanged(
    store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = MockFaultInjectionBackend()
    dest = tmp_path / "sample.jpg"
    part = tmp_path / "sample.jpg.lllarge.part"
    saved = tmp_path / "saved.part"
    asset = backend.seed_remote_asset(asset_id="sample", filename=dest.name, payload=b"copy")
    store.upsert_remote_assets("mock", [asset])
    job, _ = run_download_dry_run(
        store=store, service="mock", target_dir=tmp_path, settings=UserSettings()
    )
    replace = os.replace

    def swap(src, dst):
        if Path(src) == part:
            part.rename(saved)
            part.write_bytes(b"mine")
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", swap)
    result = await _run(store, backend, job.id)
    assert result.failed_items == 1
    assert not dest.exists()
    assert saved.read_bytes() == b"copy"
    assert part.read_bytes() == b"mine"
    assert not list(tmp_path.glob(".lllarge-*"))


async def test_resumed_copy_keeps_capture_time_and_dedup(store: StateStore, tmp_path: Path):
    backend = MockFaultInjectionBackend()
    dest = tmp_path / "sample.mov"
    payload = b"synthetic-video"
    asset = backend.seed_remote_asset(asset_id="sample", filename=dest.name, payload=payload)
    asset.checksum = "version-1"
    store.upsert_remote_assets("mock", [asset])
    backend.add_fault("sample", FaultRule(error_type="partial_download", partial_bytes=3))

    def plan():
        return run_download_dry_run(
            store=store, service="mock", target_dir=tmp_path, settings=UserSettings()
        )

    job, _ = plan()
    result = await _run(store, backend, job.id)
    assert result.completed_items == 1
    assert backend.download_calls == [("sample", 0), ("sample", 3)]
    assert dest.read_bytes() == payload
    assert dest.stat().st_mtime == datetime.fromisoformat(asset.created_at).timestamp()
    assert not list(tmp_path.glob("*.part"))
    assert not list(tmp_path.glob(".lllarge-*"))
    assert plan()[1].local_db_duplicate_count == 1

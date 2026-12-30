"""Offline comparison. Set LLLARGE_BENCHMARK=1 and run pytest -s on this file."""

from __future__ import annotations

import os
import time
from contextlib import closing
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest

from lllarge.backends import confirmations
from lllarge.backends.base import UploadReceipt
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.config import UserSettings
from lllarge.db.store import StateStore
from lllarge.engine import adaptive
from lllarge.engine.events import EventBus
from lllarge.engine.runner import TransferEngine
from lllarge.scanner.discovery import run_upload_dry_run

FILES = 48
REGISTER = 0.020
VISIBLE_AFTER = 0.100
LOOKUP = 0.005
POLL = 0.160
WINDOW = POLL / 5


class _Cloud:
    """Both paths share registration, delayed visibility and the same lookup cost."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.uploads: list[tuple[str, bytes]] = []
        self.records: dict[str, tuple[float, dict]] = {}
        self.lookup_sizes: list[int] = []

    def upload_file(self, path: Path | str, **kwargs) -> UploadReceipt:
        source = Path(path)
        body = source.read_bytes()
        master, asset = f"master-{source.name}", f"asset-{source.name}"
        time.sleep(REGISTER)
        with self.lock:
            self.uploads.append((source.name, body))
            ready = time.monotonic() + VISIBLE_AFTER
            self.records[master] = (
                ready,
                {
                    "recordName": master,
                    "recordType": "CPLMaster",
                    "fields": {"resOriginalRes": {"type": "ASSETID", "value": {"size": len(body)}}},
                },
            )
            self.records[asset] = (
                ready,
                {
                    "recordName": asset,
                    "recordType": "CPLAsset",
                    "fields": {"masterRef": {"type": "REFERENCE", "value": {"recordName": master}}},
                },
            )
        return UploadReceipt(master, asset)

    def lookup(self, *, record_names: list[str], **kwargs) -> list[dict]:
        time.sleep(LOOKUP)
        with self.lock:
            # Count every read, including empty responses before indexing finishes.
            self.lookup_sizes.append(len(record_names) // 2)
            now = time.monotonic()
            records = [
                self.records[name][1]
                for name in reversed(record_names)
                if self.records[name][0] <= now
            ]
        return records

    def upload(self, path: str) -> SimpleNamespace:
        """Legacy photos.upload holds its slot for the initial lookup and retries."""
        receipt = self.upload_file(path)
        names = [receipt.master_id, receipt.asset_id]
        delay = POLL
        while True:
            response = self.lookup(record_names=names)
            if response:
                pair = {record["recordName"]: record for record in response}
                original = pair[receipt.master_id]["fields"]["resOriginalRes"]["value"]
                return SimpleNamespace(
                    id=pair[receipt.asset_id]["recordName"], size=original["size"]
                )
            time.sleep(delay)
            delay = min(delay * 2, confirmations.UPLOAD_HYDRATION_MAX_INTERVAL)


async def _run(root: Path, source: Path, payloads: dict[str, bytes], *, grouped: bool) -> None:
    cloud = _Cloud()
    photos = SimpleNamespace(session=object())
    if grouped:
        photos.upload_file = cloud.upload_file
        photos.lookup = cloud.lookup
    else:
        photos.upload = cloud.upload
    backend = ICloudPhotosBackend(root / "sessions")
    backend._api = SimpleNamespace(photos=photos, requires_2fa=False, is_trusted_session=True)
    settings = UserSettings(concurrency="auto", prevent_sleep=False)
    with closing(StateStore(root / "state.sqlite")) as store:
        job, summary = run_upload_dry_run(
            store=store, sources=[source], service=backend.service_name, settings=settings
        )
        assert summary.to_transfer_count == len(payloads)
        engine = TransferEngine(store=store, backend=backend, events=EventBus(), settings=settings)
        try:
            start = time.perf_counter()
            await engine.start_job(job.id)
            await engine.wait_job(job.id, timeout=330)
            elapsed = time.perf_counter() - start
        finally:
            await engine.shutdown()
            await backend.close()

        final = store.get_job(job.id)
        assert final and final.status == "completed" and final.completed_items == len(payloads)
        items = store.list_items(job.id, status="completed", limit=len(payloads)).items
        assert {item.filename: item.remote_asset_id for item in items} == {
            name: f"asset-{name}" for name in payloads
        }
        assert all(not item.pending_asset_id and not item.upload_uncertain for item in items)

    assert sorted(cloud.uploads) == sorted(payloads.items())
    sizes = cloud.lookup_sizes
    assert sum(sizes) >= len(payloads)
    assert all(1 <= size <= (confirmations.MAX_BATCH if grouped else 1) for size in sizes)
    print(
        f"{root.name}: wall={elapsed:.3f}s registrations={len(cloud.uploads)} "
        f"lookups={len(sizes)} grouped_lookups={sum(n > 1 for n in sizes)} "
        f"file_checks={sum(sizes)} max_files_per_lookup={max(sizes)}"
    )


@pytest.mark.skipif(os.getenv("LLLARGE_BENCHMARK") != "1", reason="Opt-in offline benchmark")
@pytest.mark.asyncio
async def test_confirmation_benchmark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "synthetic"
    source.mkdir()
    payloads = {f"{i:03}.jpg": bytes([i]) * (4096 + i) for i in range(FILES)}
    for name, body in payloads.items():
        (source / name).write_bytes(body)

    # Keep both auto schedulers at their initial sender budget throughout the comparison.
    monkeypatch.setattr(adaptive, "WINDOW", float("inf"))
    monkeypatch.setattr(confirmations, "LOOKUP_WINDOW", WINDOW)
    monkeypatch.setattr(confirmations, "UPLOAD_HYDRATION_INTERVAL", POLL)
    monkeypatch.setattr(confirmations, "UPLOAD_HYDRATION_MAX_INTERVAL", POLL * 4)
    print(
        f"\nSynthetic files={FILES} senders={adaptive.AdaptiveLimit(0).limit} "
        f"registration={REGISTER}s visibility_lag={VISIBLE_AFTER}s lookup={LOOKUP}s "
        f"retry={POLL}s doubling up to {POLL * 4}s grouping_window={WINDOW}s"
    )
    await _run(tmp_path / "legacy", source, payloads, grouped=False)
    await _run(tmp_path / "grouped", source, payloads, grouped=True)
    assert {p.name: p.read_bytes() for p in source.iterdir()} == payloads


@pytest.mark.skipif(os.getenv("LLLARGE_STRESS") != "1", reason="Opt-in 14k registrations")
async def test_confirmation_stress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "synthetic"
    source.mkdir()
    payloads = {f"{i:05}.jpg": i.to_bytes(4, "little") * 64 for i in range(14000)}
    for name, body in payloads.items():
        (source / name).write_bytes(body)
    monkeypatch.setitem(globals(), "REGISTER", 0.001)
    monkeypatch.setitem(globals(), "VISIBLE_AFTER", 0.015)
    monkeypatch.setitem(globals(), "LOOKUP", 0.001)
    monkeypatch.setattr(confirmations, "LOOKUP_WINDOW", 0.01)
    monkeypatch.setattr(confirmations, "UPLOAD_HYDRATION_INTERVAL", 0.02)
    await _run(tmp_path / "grouped", source, payloads, grouped=True)
    assert {p.name: p.read_bytes() for p in source.iterdir()} == payloads

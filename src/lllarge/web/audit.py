"""Compare a job with a published catalog only at queue boundaries."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path

from lllarge.db.store import StateStore
from lllarge.errors import AuthExpiredError
from lllarge.i18n import tr
from lllarge.models import ItemRecord, JobRecord
from lllarge.platform.paths import to_os_path
from lllarge.scanner.catalog import CatalogInterrupted, UploadCatalog, _resources
from lllarge.scanner.metadata import compute_sha256_streaming
from lllarge.scanner.motion_upload import MOTION_PARTS, verified_resource
from lllarge.scanner.smart_plan import checked_source, span_digest
from lllarge.web.catalog import CloudCatalog
from lllarge.web.smart_review import review_smart


def _parts(item: ItemRecord, *, verify: bool = False) -> list[tuple[int, str | None]]:
    if not item.companion_path and not verify:
        return [(item.total_size_bytes, item.sha256)]
    parts = []
    try:
        if item.smart_json:
            data = json.loads(item.smart_json)
            path = Path(item.primary_path)
            checked_source(path, data)
            if item.item_kind in MOTION_PARTS:
                resource = verified_resource(item, data)
                return [(resource.length, item.sha256)]
            if item.item_kind == "motion_clip":
                _, digest = span_digest(path, data["offset"], data["length"])
                return [(data["length"], digest)] if digest == item.sha256 else []
        for name, digest in (
            (item.primary_path, item.sha256),
            (item.companion_path, item.companion_sha256),
        ):
            if name:
                path = Path(name)
                size = to_os_path(path).stat().st_size
                if verify and compute_sha256_streaming(path) != digest:
                    return []
                parts.append((size, digest))
    except OSError:
        return []
    return parts if sum(size for size, _ in parts) == item.total_size_bytes else []


class Snapshot:
    """Metadata only. A Live Photo requires both resource hashes under one ID."""

    def __init__(
        self, store: StateStore, service: str, account: str, plan: UploadCatalog | None = None
    ):
        if not store.catalog_stamp(service, account):
            raise CatalogInterrupted
        self.by_id = defaultdict(list)
        self.exact = {}
        self.groups = defaultdict(list)
        self.sizes = Counter()
        self.unknown = 0
        after = ""
        while page := store.catalog_page(service, after):
            after = page[-1].remote_asset_id
            for asset, part, _, variant, digest in _resources(store, service, account, page):
                if plan:
                    digest = plan.temporary.get((asset.remote_asset_id, variant), digest)
                key = (part.size_bytes, digest)
                self.by_id[asset.remote_asset_id].append(key)
                if part.size_bytes and digest:
                    self.exact.setdefault(key, asset.remote_asset_id)
            for asset in page:
                parts = tuple(self.by_id[asset.remote_asset_id])
                self.sizes[tuple(size for size, _ in parts)] += 1
                if all(size > 0 and digest for size, digest in parts):
                    self.groups[parts].append((asset.remote_asset_id, asset.filename))
                else:
                    self.unknown += 1

    def duplicates(
        self,
        before: set[str] | None,
        ours: set[str],
        *,
        library: bool,
        offset: int = 0,
        limit: int = 50,
    ) -> dict:
        groups = []
        count = extra = size = 0
        for key, members in self.groups.items():
            if len(members) < 2:
                continue
            new = sum(rid not in before for rid, _ in members) if before is not None else 0
            if not library and not new:
                continue
            copies = len(members) - 1 if library else min(new, len(members) - 1)
            unit = sum(length for length, _ in key)
            extra += copies
            size += unit * copies
            if offset <= count < offset + limit:
                groups.append(
                    {
                        "bytes": unit,
                        "live": len(key) > 1,
                        "members": [
                            {
                                "name": name,
                                "before": rid in before if before is not None else None,
                                "job": rid in ours,
                            }
                            for rid, name in members
                        ],
                    }
                )
            count += 1
        return {
            "groups": groups,
            "total": count,
            "copies": extra,
            "bytes": size,
            "unknown": self.unknown,
            "baseline": before is not None,
        }

    def compare(self, item: ItemRecord) -> str:
        expected = _parts(item)
        if not expected:
            return "unknown"
        actual = []
        for rid in dict.fromkeys((item.remote_asset_id, item.companion_remote_asset_id)):
            if rid:
                if rid not in self.by_id:
                    return "missing"
                actual.extend(self.by_id[rid])
        if item.item_kind in MOTION_PARTS and len(actual) == 2:
            actual = [actual[1 if item.item_kind == "motion_movie" else 0]]
        if not actual or len(actual) != len(expected):
            return "unknown"
        for (size, digest), (length, checksum) in zip(expected, actual, strict=True):
            if (length and size != length) or (checksum and digest and checksum != digest):
                return "different"
        if any(not length or not checksum for length, checksum in actual):
            return "unknown"
        return "verified" if actual == expected else "unknown"


def _claimed(items: list[ItemRecord]) -> set[str]:
    return {
        rid
        for item in items
        if item.status == "completed"
        for rid in (item.remote_asset_id, item.companion_remote_asset_id)
        if rid
    }


class UploadAudit:
    # Measured from the first incomplete snapshot, never from the last attempt.
    checkpoints = (300, 900, 1800)

    def __init__(
        self,
        cloud: CloudCatalog,
        progress: Callable[[str, float], None],
        preflight_changed: asyncio.Event,
    ):
        self.progress = progress
        self.preflight_changed = preflight_changed
        self.cloud = cloud
        self.store = cloud.store

    def _items(self, job: JobRecord) -> list[ItemRecord]:
        return self.store.list_items(job.id, limit=job.total_items).items

    def _replan(self, job: JobRecord, account: str) -> None:
        snapshot = Snapshot(self.store, job.service, account)
        changes = []
        for item in self._items(job):
            if item.upload_uncertain or item.pending_asset_id:
                continue
            # Never expand an approved plan. Only remove work on a fresh exact match.
            if item.status not in ("queued", "retry_wait"):
                continue
            parts = _parts(item)
            hits = [snapshot.exact.get(part) for part in parts]
            if not parts:
                continue
            if item.companion_path and item.remote_asset_id:
                if hits[1] and parts[0] in snapshot.by_id.get(item.remote_asset_id, ()):
                    self.store.update_item_status(
                        item.id,
                        "completed",
                        companion_remote_asset_id=hits[1],
                        clear_error=True,
                    )
            elif all(hits):
                changes.append((hits[0], item.id))
            elif len(hits) == 2 and any(hits):
                if hits[0]:
                    self.store.update_item_status(item.id, "queued", remote_asset_id=hits[0])
                else:
                    # The plan can split a pair, but a running pair cannot send only its still.
                    self.store.update_item_status(
                        item.id,
                        "failed",
                        error_code="LivePhotoPlanChanged",
                        error_user_message=tr("msg.video_uploaded"),
                    )
        self.store.update_plan_matches(changes)

    def _resolve(
        self, item: ItemRecord, snapshot: Snapshot, *, defer: bool, read_only: bool
    ) -> str:
        # No name, timestamp or HTTP status alone can prove the original exists.
        parts = _parts(item, verify=True)
        ids = [snapshot.exact.get(key) for key in parts]
        if item.companion_path and item.remote_asset_id and ids:
            ids[0] = (
                item.remote_asset_id
                if parts[0] in snapshot.by_id.get(item.remote_asset_id, ())
                else None
            )
        current = int(bool(item.companion_path and item.remote_asset_id))
        if item.pending_asset_id and ids:
            rid = item.pending_asset_id
            ids[current] = rid if parts[current] in snapshot.by_id.get(rid, ()) else None
        if ids and all(ids):
            self.store.update_item_status(
                item.id,
                "completed",
                remote_asset_id=ids[0],
                companion_remote_asset_id=ids[1] if len(ids) == 2 else None,
                clear_error=True,
            )
        elif not read_only and len(ids) == 2 and ids[0] and not current:
            self.store.queue_live_video(item.id, ids[0])
            return "live_video"
        elif defer:
            return "waiting"
        else:
            self.store.update_item_status(
                item.id,
                "failed",
                error_code="UploadUnconfirmed",
                error_user_message=tr("msg.copy_uncertain"),
            )
            return "unresolved"
        return "verified"

    @staticmethod
    def _disputed(item: ItemRecord) -> bool:
        return item.status == "verifying" or (
            item.status == "failed"
            and item.upload_uncertain
            and item.last_error_code == "UploadUnconfirmed"
        )

    def _plan(self, job: JobRecord, deep: bool, recover: set[int]) -> UploadCatalog:
        plan = UploadCatalog(set())
        for item in self._items(job):
            if self._disputed(item) or item.id in recover:
                plan.sizes.update(size for size, _ in _parts(item) if size > 0)
            if deep and item.status == "completed":
                plan.read_ids.update(_claimed([item]))
        return plan

    def _finish(
        self,
        job: JobRecord,
        account: str,
        stop: asyncio.Event,
        plan: UploadCatalog,
        recover: set[int],
        defer: bool,
        read_only: bool,
    ) -> str:
        snapshot = Snapshot(self.store, job.service, account, plan)
        pending = Counter()
        unsent = []
        for item in self._items(job):
            if stop.is_set():
                raise CatalogInterrupted
            if self._disputed(item):
                pending[self._resolve(item, snapshot, defer=defer, read_only=read_only)] += 1
            elif item.id in recover:
                parts = _parts(item, verify=True)
                # A missing index entry alone never authorizes a new upload.
                if parts and all(
                    digest and not plan.uncertain(size) and (size, digest) not in snapshot.exact
                    for size, digest in parts
                ):
                    unsent.append(item.id)
                elif parts and all(key in snapshot.exact for key in parts):
                    self.store.update_item_status(
                        item.id,
                        "completed",
                        clear_error=True,
                        remote_asset_id=snapshot.exact[parts[0]],
                        companion_remote_asset_id=snapshot.exact[parts[1]]
                        if len(parts) == 2
                        else None,
                    )
        if stop.is_set():
            raise CatalogInterrupted
        waiting = pending.pop("waiting", 0)
        if pending:
            self.cloud.events.publish("audit_checks", dict(pending))
        if unsent and self.store.recover_unsent(job.id, unsent):
            return "send"
        if pending["live_video"]:
            return "send"
        items = self._items(job)
        results = [(snapshot.compare(i), i.id) for i in items if i.status == "completed"]
        counts = Counter(status for status, _ in results)
        if defer and (waiting or counts["missing"]):
            return "wait"
        before = self.store.baseline(job.id)
        report = snapshot.duplicates(before, _claimed(items), library=False, limit=0)
        counts.update(
            recovery_attempted=self.store.review_state(job.id)["recovered"],
            groups=report["total"],
            copies=report["copies"],
            bytes=report["bytes"],
            incomplete=report["unknown"],
            baseline=int(before is not None),
            unresolved=sum(i.last_error_code == "UploadUnconfirmed" for i in items),
        )
        if stop.is_set():
            raise CatalogInterrupted
        self.store.save_audit(job.id, dict(counts), results)
        self.cloud.events.publish("audit_result", dict(counts))
        return "done"

    async def _wait(self, job_id: str, deadline: float, stop: asyncio.Event) -> None:
        self.progress(job_id, deadline)
        try:
            await asyncio.wait_for(stop.wait(), max(0, deadline - time.time()))
        except TimeoutError:
            return
        finally:
            self.progress(job_id, 0)
        raise CatalogInterrupted

    async def run(self, job: JobRecord, final: bool, stop: asyncio.Event) -> bool:
        config = json.loads(job.config_json)
        account = config.get("account_key")
        check = config.get("check_remote", True)
        pending = self.store.list_items(job.id, status="verifying", limit=1).total
        if not account and job.service == "mock":
            return False
        state = self.store.review_state(job.id)
        read_only = state["mode"] != "auto"
        if not check and not read_only and not (final and (pending or job.audit)):
            return False
        if not final:
            self.preflight_changed.clear()
        auth = await self.cloud.backend.get_auth_state(include_quota=False)
        if not account or not auth.authenticated or account != auth.account_key:
            raise AuthExpiredError("Account changed")
        if not final:
            # A completed job without queued files is an explicit verification-only run.
            if read_only:
                return False
            stamp = self.store.catalog_stamp(job.service, account)
            if job.status != "ready" or not stamp or config.get("plan_stamp") != stamp:
                await self.cloud.refresh(
                    account, UploadCatalog(set()), phase="resume", stop=stop.is_set
                )
                self.preflight_changed.set()
            await asyncio.to_thread(
                self.store.prepare_audit, job, account, capture=job.status == "ready"
            )
            # A retry can land after the worker read the queue. Reconcile against
            # the same published catalog again, without another iCloud listing.
            while self.preflight_changed.is_set() and not stop.is_set():
                self.preflight_changed.clear()
                await asyncio.to_thread(self._replan, job, account)
            return False

        # A resumed review preserves its deadline. A manual check is one read-only pass.
        step, started = state["step"], state["started"]
        deadlines = () if read_only else self.checkpoints
        recover = (
            await asyncio.to_thread(self.store.recovery_candidates, job.id)
            if check and not read_only and not state["recovered"]
            else set()
        )
        while not stop.is_set():
            if started is not None and step < len(deadlines):
                await self._wait(job.id, started + deadlines[step], stop)
                if stop.is_set():
                    raise CatalogInterrupted
                # Coalesce elapsed deadlines after a long pause.
                step += 1
                while step < len(deadlines) and started + deadlines[step] <= time.time():
                    step += 1
                auth = await self.cloud.backend.get_auth_state(include_quota=False)
                if not auth.authenticated or auth.account_key != account:
                    raise AuthExpiredError("Account changed")
            plan = await asyncio.to_thread(self._plan, job, state["mode"] == "deep", recover)
            verify = bool(plan.sizes or plan.read_ids)
            await self.cloud.refresh(
                account,
                plan if verify else None,
                verify=verify,
                phase="final",
                stop=stop.is_set,
            )
            outcome = await asyncio.to_thread(
                self._finish,
                job,
                account,
                stop,
                plan,
                recover,
                step < len(deadlines),
                read_only,
            )
            if outcome != "wait":
                if outcome == "done" and config.get("smart_switch"):
                    await review_smart(self.cloud, job, account, stop, write=not read_only)
                return outcome == "send"
            started = started or time.time()
            self.store.review_checkpoint(job.id, started, step)
        raise CatalogInterrupted

    async def report(self, account: str, job: JobRecord | None, deep: bool, offset: int) -> dict:
        service = self.cloud.backend.service_name
        if not self.store.catalog_stamp(service, account) or (not job and not offset):
            await self.cloud.refresh(account)
        snapshot = await asyncio.to_thread(Snapshot, self.store, service, account)
        if deep:
            sizes = {
                size
                for key, count in snapshot.sizes.items()
                if count > 1
                for size in key
                if size > 0
            }
            if sizes and snapshot.unknown:
                plan = UploadCatalog(sizes)
                await self.cloud.refresh(account, plan, verify=True)
                snapshot = await asyncio.to_thread(Snapshot, self.store, service, account, plan)
        before = await asyncio.to_thread(self.store.baseline, job.id) if job else None
        ours = _claimed(await asyncio.to_thread(self._items, job)) if job else set()
        return snapshot.duplicates(before, ours, library=job is None, offset=offset)

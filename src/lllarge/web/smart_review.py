"""Read back Smart Switch results. Metadata work never enqueues media."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime

from lllarge.errors import AuthExpiredError, LLLargeError, TransientNetworkError
from lllarge.models import JobRecord
from lllarge.scanner.catalog import CatalogInterrupted, _resources
from lllarge.scanner.motion_upload import MOTION_PARTS
from lllarge.scanner.smart_plan import operation
from lllarge.web.catalog import CloudCatalog


def _key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _date_status(info: dict, remote_date: str | None) -> str:
    if (
        not remote_date
        or not info["captured_at"]
        or info["date_source"] in ("unknown", "mtime", "modified")
    ):
        return "unknown"
    try:
        a, b = (datetime.fromisoformat(d) for d in (info["captured_at"], remote_date))
        if not (a.tzinfo and b.tzinfo):
            return "unknown"
        precision = "milliseconds" if a.microsecond and b.microsecond else "seconds"
        return (
            "matched"
            if a.astimezone(UTC).isoformat(timespec=precision)
            == b.astimezone(UTC).isoformat(timespec=precision)
            else "different"
        )
    except (TypeError, ValueError, OverflowError):
        return "unknown"


def _pair_states(rows, resources):
    """Only both exact hashes under the same Live Photo ID prove native pairing."""
    components = defaultdict(dict)
    for row in rows:
        if row["item_kind"] in MOTION_PARTS:
            key = (row["total_size_bytes"], row["sha256"])
            hits = resources.get(key, set())
            if len(hits) == 1:
                components[row["primary_path"]][row["item_kind"]] = next(iter(hits))
    states = {}
    for path, parts in components.items():
        if parts.keys() != MOTION_PARTS:
            continue
        still, sub = parts["motion_still"]
        video, paired = parts["motion_movie"]
        if not sub and paired and still == video:
            states[path] = "joined"
        elif not sub and not paired and still != video:
            states[path] = "separate"
    return states


def _verified_rows(cloud: CloudCatalog, job: JobRecord, account: str, stop: asyncio.Event):
    store = cloud.store
    stamp = store.catalog_stamp(job.service, account)
    if not stamp:
        raise CatalogInterrupted
    rows = store.smart_snapshot(job.id)
    baseline = store.baseline(job.id)
    wanted = {r["sha256"] for r in rows}
    pair_hashes = {r["sha256"] for r in rows if r["item_kind"] in MOTION_PARTS and r["sha256"]}
    resources = defaultdict(set)
    submitted = {
        r["sha256"]: r["remote_asset_id"]
        for r in rows
        if r["status"] == "completed" and r["remote_asset_id"]
    }
    known = set(submitted.values())
    dates = {}
    matches = defaultdict(set)
    after = ""
    while page := store.catalog_page(job.service, after):
        if stop.is_set():
            raise CatalogInterrupted
        after = page[-1].remote_asset_id
        for asset, part, movie, _, digest in _resources(store, job.service, account, page):
            rid = asset.remote_asset_id
            if digest in pair_hashes:
                resources[(part.size_bytes, digest)].add((rid, movie))
            if not movie and (rid in known or digest in wanted):
                dates[rid] = (asset.created_at, part.size_bytes, digest)
                if digest:
                    matches[(part.size_bytes, digest)].add(rid)
    if store.catalog_stamp(job.service, account) != stamp:
        raise CatalogInterrupted
    results = []
    states = _pair_states(rows, resources)
    links = {}
    for row in rows:
        digest = row["sha256"]
        size = row["total_size_bytes"]
        data = json.loads(row["smart_json"])
        rid = submitted.get(digest)
        new = bool(rid and baseline is not None and rid not in baseline)
        expected = (size, digest)
        possible = matches.get(expected, set())
        if not new:
            rid = next(iter(possible)) if len(possible) == 1 and digest else None
            if data.get("existing") and rid != data.get("existing_id"):
                rid = None
        if rid and (
            rid not in dates or dates[rid][1] != size or (dates[rid][2] and digest != dates[rid][2])
        ):
            rid = None
        data["remote_id"] = rid
        if row["item_kind"] in MOTION_PARTS:
            data["live_status"] = states.get(row["primary_path"], "unverified")
        if row["item_kind"] != "motion_movie":
            data["date_status"] = _date_status(data, dates[rid][0] if rid else None)
        if row["item_kind"] not in ("motion_clip", "motion_movie") and rid:
            links[row["primary_path"]] = rid
        results.append((row, data, new))
    return results, links


class LibraryActions:
    def __init__(self, cloud: CloudCatalog, account: str, stop: asyncio.Event):
        self.cloud = cloud
        self.backend = cloud.backend
        self.store = cloud.store
        self.account = account
        self.stop = stop
        self.albums = None
        self.outcomes = {}

    async def verify_account(self) -> None:
        if self.stop.is_set():
            raise CatalogInterrupted
        state = await self.backend.get_auth_state(include_quota=False)
        if not state.authenticated or state.account_key != self.account:
            raise AuthExpiredError("Account changed")

    async def album(self, name: str, selected: str | None, write: bool) -> str | None:
        if self.albums is None:
            self.albums = await self.backend.list_albums()
        if selected:
            return selected if selected in self.albums else None
        key = _key("create", name)
        prior = self.store.smart_operation(self.account, key)
        if prior:
            rid = prior["remote_id"]
            if not rid:
                rid = await self.backend.find_created_album(key)
                if rid and rid not in self.albums:
                    self.albums = await self.backend.list_albums()
            if rid:
                if self.albums.get(rid) != name:
                    return None
                if prior["status"] != "confirmed":
                    self.store.record_smart_operation(self.account, key, "confirmed", rid)
                return rid
            # No acknowledgement and a complete lookup found no record. Both
            # adapters enforce create-only semantics for this same key.
            if prior["status"] != "sending":
                return None
        if not write:
            return None
        await self.verify_account()
        self.store.record_smart_operation(self.account, key, "sending")
        rid = await self.backend.create_album(name, key)
        self.store.record_smart_operation(self.account, key, "checking", rid)
        self.albums = await self.backend.list_albums()
        if not rid or self.albums.get(rid) != name:
            return None
        self.store.record_smart_operation(self.account, key, "confirmed", rid)
        return rid

    async def apply(
        self, kind: str, rid: str, album: str, selected: str | None, *, write: bool
    ) -> str:
        await self.verify_account()
        target = await self.album(album, selected, write) if kind == "album" else ""
        if target is None:
            return "uncertain"
        key = _key(kind, rid, target)
        if key in self.outcomes:
            return self.outcomes[key]

        existing = self.store.smart_operation(self.account, key)
        # A user may have undone a previously confirmed change on another device.
        may_write = write and (not existing or existing["status"] != "confirmed")
        if kind == "album":
            if may_write:
                # AlbumBackend performs both the precondition and read-back lookups.
                await self.verify_account()
                self.store.record_smart_operation(self.account, key, "sending")
                if not await self.backend.add_to_album(target, rid):
                    self.store.record_smart_operation(self.account, key, "uncertain")
                    return "uncertain"
            elif not await self.backend.album_contains(target, rid):
                return "uncertain"
        elif not await self.backend.is_favorite(rid):
            if not may_write:
                return "uncertain"
            await self.verify_account()
            self.store.record_smart_operation(self.account, key, "sending")
            await self.backend.mark_favorite(rid)
            if not await self.backend.is_favorite(rid):
                self.store.record_smart_operation(self.account, key, "uncertain")
                return "uncertain"
        self.store.record_smart_operation(self.account, key, "confirmed", rid)
        self.outcomes[key] = "confirmed"
        return "confirmed"


async def review_smart(
    cloud: CloudCatalog, job: JobRecord, account: str, stop: asyncio.Event, *, write: bool
):
    actions = LibraryActions(cloud, account, stop)
    await actions.verify_account()
    opts = cloud.store.smart_options(job.id)
    results, links = await asyncio.to_thread(_verified_rows, cloud, job, account, stop)
    updates, collections = [], []
    totals = Counter(
        confirmed_dates=0,
        different_dates=0,
        unknown_dates=0,
        confirmed_actions=0,
        incomplete_actions=0,
        live_joined=0,
        live_separate=0,
        live_unverified=0,
    )
    seen = set()
    throttled = False
    for index, (row, data, new) in enumerate(results):
        if not index % 100:
            if stop.is_set():
                raise CatalogInterrupted
            await asyncio.sleep(0)
        rid = data.get("remote_id")
        if row["item_kind"] == "motion_still":
            totals["live_" + data["live_status"]] += 1
        if row["item_kind"] not in ("motion_clip", "motion_movie"):
            state = data["date_status"]
            totals[
                {
                    "matched": "confirmed_dates",
                    "different": "different_dates",
                    "unknown": "unknown_dates",
                }[state]
            ] += 1
            album, selected = operation(data, opts)
            for kind in ("album", "favorite"):
                field = kind + "_status"
                if data[field] in ("off", "skipped"):
                    continue
                if not throttled:
                    if not rid or data.get("ambiguous"):
                        data[field] = "uncertain"
                    elif not new and not (opts.get("apply_existing") and data.get("existing")):
                        data[field] = "skipped"
                    else:
                        try:
                            data[field] = await actions.apply(
                                kind,
                                rid,
                                album,
                                selected,
                                write=write and data[field] != "confirmed",
                            )
                        except AuthExpiredError:
                            raise
                        except TransientNetworkError as exc:
                            if cloud.on_throttle and exc.http_status in (421, 429, 503):
                                cloud.on_throttle(exc)
                            data[field] = "uncertain"
                            throttled = True
                        except (LLLargeError, OSError):
                            data[field] = "failed"
                key = (kind, row["sha256"], selected or album if kind == "album" else "")
                if key not in seen and data[field] != "skipped":
                    seen.add(key)
                    totals[
                        "confirmed_actions" if data[field] == "confirmed" else "incomplete_actions"
                    ] += 1
            if rid:
                collections.append(
                    (
                        account,
                        rid,
                        data["backup_id"],
                        data["folder"],
                        row["filename"],
                        int(data["origin"]),
                        data["favorite"],
                        state,
                        data["album_status"],
                        data["favorite_status"],
                        links.get(data.get("linked_path")),
                    )
                )
        updates.append((row["id"], json.dumps(data, ensure_ascii=False, separators=(",", ":"))))
    await actions.verify_account()
    await asyncio.to_thread(
        cloud.store.save_smart_results, job.id, updates, collections, dict(totals)
    )

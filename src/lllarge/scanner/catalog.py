"""Refresh metadata in batches. Only an explicit second pass reads cloud originals."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from lllarge.backends.base import CloudBackend
from lllarge.db.store import StateStore
from lllarge.errors import TransientNetworkError
from lllarge.models import RemoteAsset


@dataclass
class UploadCatalog:
    sizes: set[int]
    matches: dict[tuple[int, str], tuple[str, str]] = field(default_factory=dict)
    ambiguous: set[tuple[int, str]] = field(default_factory=set)
    unknown: set[int] = field(default_factory=set)
    total: int = 0
    missing: int = 0
    stamp: str | None = None
    hashed_bytes: int = 0
    temporary: dict[tuple[str, str], str] = field(default_factory=dict)

    # An explicit full check reads these originals even if a cached hash exists.
    read_ids: set[str] = field(default_factory=set)

    def uncertain(self, size: int) -> bool:
        # A missing remote size cannot exclude any local file.
        return size not in self.sizes or 0 in self.unknown or size in self.unknown


def _resources(store: StateStore, service: str, account: str, batch: list[RemoteAsset]):
    resources = []
    for asset in batch:
        for movie in (False, True) if asset.is_live_photo else (False,):
            part = (
                asset.model_copy(
                    update={
                        "size_bytes": asset.live_video_size_bytes or 0,
                        "checksum": asset.live_video_checksum,
                    }
                )
                if movie
                else asset
            )
            variant = "live_photo_video" if movie else "file"
            if part.checksum and re.fullmatch(r"[a-fA-F0-9]{64}", part.checksum):
                digest = part.checksum.lower()
            else:
                digest = store.resource_hash(service, account, part, variant)
            resources.append((asset, part, movie, variant, digest))
    return resources


async def refresh_catalog(
    store: StateStore,
    backend: CloudBackend,
    account: str,
    catalog: UploadCatalog | None = None,
    *,
    verify_content: bool = False,
    progress: Callable[[int, int], None] | None = None,
    reuse: bool = False,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Caller serializes refreshes. The previous index stays visible until commit."""
    service = backend.service_name
    total = verified = 0
    batch: list[RemoteAsset] = []

    async def flush() -> None:
        nonlocal total, verified
        if not reuse:
            await asyncio.to_thread(store.stage_catalog, service, batch)
        if catalog is not None:
            parts = await asyncio.to_thread(_resources, store, service, account, batch)
            missing = set()
            for asset, part, movie, variant, digest in parts:
                size = max(0, part.size_bytes)
                candidate = size in catalog.sizes
                force = asset.remote_asset_id in catalog.read_ids
                if size and verify_content and (force or (candidate and not digest)):
                    if should_stop and should_stop():
                        raise CatalogInterrupted
                    if progress:
                        progress(total, verified + 1)
                    digest = await backend.hash_original(asset, live_video=movie)
                    await asyncio.to_thread(
                        store.cache_verified_hash, service, account, part, variant, digest
                    )
                    catalog.temporary[asset.remote_asset_id, variant] = digest
                    catalog.hashed_bytes += size
                    verified += 1
                if not digest or not size:
                    missing.add(asset.remote_asset_id)
                    if candidate or not size:
                        catalog.unknown.add(size)
                elif candidate:
                    previous = catalog.matches.setdefault(
                        (size, digest), (asset.remote_asset_id, asset.filename)
                    )
                    if previous[0] != asset.remote_asset_id or movie:
                        catalog.ambiguous.add((size, digest))
            catalog.missing += len(missing)
        total += len(batch)
        batch.clear()
        if progress:
            progress(total, 0)

    if reuse:
        # Traverse a verified snapshot by primary key, without copying or sorting it.
        assert catalog is not None and not verify_content
        after = ""
        while batch := await asyncio.to_thread(store.catalog_page, service, after):
            after = batch[-1].remote_asset_id
            await flush()
        catalog.total = total
        return total

    await asyncio.to_thread(store.begin_catalog)
    try:
        async for asset in backend.iter_remote_assets():
            if should_stop and should_stop():
                raise CatalogInterrupted
            if not asset.remote_asset_id:
                raise TransientNetworkError("Missing catalog identifier")
            batch.append(asset)
            if len(batch) == 64:
                await flush()
                if should_stop and should_stop():
                    raise CatalogInterrupted
        if batch:
            await flush()
        if should_stop and should_stop():
            raise CatalogInterrupted
        await asyncio.to_thread(store.publish_catalog, service, account)
        if catalog is not None:
            catalog.total = total
        return total
    finally:
        await asyncio.to_thread(store.discard_catalog)


class CatalogInterrupted(Exception):
    """A low-priority metadata pass yielded to an account change or shutdown."""

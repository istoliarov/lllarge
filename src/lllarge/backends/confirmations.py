"""Coalesce read-only CloudKit lookups without batching upload writes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from lllarge.backends.base import ConfirmationDeferred, UploadReceipt, UploadResult
from lllarge.backends.photos_http import check_cloud_error
from lllarge.errors import ConfirmationTimeout, PermanentAssetError
from lllarge.i18n import tr

UPLOAD_HYDRATION_INTERVAL = 2.0
UPLOAD_HYDRATION_MAX_INTERVAL = 8.0
UPLOAD_HYDRATION_TIMEOUT = 60.0
LOOKUP_WINDOW = 0.4
MAX_BATCH = 32


def unconfirmed() -> PermanentAssetError:
    error = PermanentAssetError(
        "iCloud did not confirm the registered original",
        code="UploadUnconfirmed",
        user_message=tr("msg.copy_unverified"),
    )
    error.upload_uncertain = True
    return error


@dataclass(slots=True)
class _Pending:
    client: Any
    receipt: UploadReceipt
    size: int
    can_poll: Callable[[], bool]
    future: asyncio.Future[UploadResult]
    deadline: float
    interval: float
    due: float = 0.0


def _lookup(client: Any, names: list[str]) -> dict[str, Any]:
    records: dict[str, Any] = {}
    for record in client.lookup(record_names=names):
        name = record.get("recordName")
        if name in names:
            # Never match by position or guess between duplicated records.
            records[name] = record if name not in records else None
        elif not name:
            check_cloud_error(record)
    return records


def _value(record: dict, key: str) -> Any:
    return record.get("fields", {}).get(key, {}).get("value")


def _verify(entry: _Pending, records: dict[str, Any]) -> UploadResult | None:
    receipt = entry.receipt
    master = records.get(receipt.master_id)
    asset = records.get(receipt.asset_id)
    for record in (master, asset):
        if record and record.get("serverErrorCode") != "NOT_FOUND":
            check_cloud_error(record)
    if not master or not asset or master.get("serverErrorCode") or asset.get("serverErrorCode"):
        return None
    if (
        master.get("recordType") != "CPLMaster"
        or asset.get("recordType") != "CPLAsset"
        or _value(master, "isDeleted")
        or _value(asset, "isDeleted")
        or master.get("deleted")
        or asset.get("deleted")
    ):
        raise unconfirmed()
    ref = _value(asset, "masterRef")
    token = _value(master, "resOriginalRes")
    if not ref or not token or token.get("size") is None:
        return None
    size = token["size"]
    if ref.get("recordName") != receipt.master_id or type(size) is not int or size != entry.size:
        raise unconfirmed()
    return UploadResult(remote_asset_id=receipt.asset_id, remote_size_bytes=size)


class UploadConfirmations:
    """One bounded lookup at a time per backend, with per-file backoff and deadline."""

    def __init__(self) -> None:
        self._pending: list[_Pending] = []
        self._task: asyncio.Task[None] | None = None
        self.reset_timing()

    def reset_timing(self) -> None:
        self._initial_delay = 0.0

    def _learn_delay(self, checked: int, missing: int) -> None:
        # Only first observations count. A late video must not dominate later batches.
        if checked and missing * 2 >= checked:
            self._initial_delay = min(
                UPLOAD_HYDRATION_INTERVAL, self._initial_delay + LOOKUP_WINDOW
            )
        elif checked and not missing:
            self._initial_delay = max(0.0, self._initial_delay - LOOKUP_WINDOW / 4)

    async def confirm(
        self,
        client: Any,
        receipt: UploadReceipt,
        size: int,
        can_poll: Callable[[], bool],
    ) -> UploadResult:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[UploadResult] = loop.create_future()
        self._pending.append(
            _Pending(
                client,
                receipt,
                size,
                can_poll,
                future,
                loop.time() + UPLOAD_HYDRATION_TIMEOUT,
                interval=UPLOAD_HYDRATION_INTERVAL,
                due=loop.time() + min(self._initial_delay, UPLOAD_HYDRATION_TIMEOUT),
            )
        )
        if self._task is None:
            self._task = asyncio.create_task(self._drain())
        return await future

    async def _drain(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while self._pending:
                await asyncio.sleep(LOOKUP_WINDOW)
                now = loop.time()
                batch: list[_Pending] = []
                for entry in self._pending:
                    if entry.future.done():
                        continue
                    if not entry.can_poll():
                        entry.future.set_exception(ConfirmationDeferred())
                    elif now >= entry.due and len(batch) < MAX_BATCH:
                        if not batch or entry.client is batch[0].client:
                            batch.append(entry)
                if batch:
                    await self._poll(batch)
                self._pending = [e for e in self._pending if not e.future.done()]
        finally:
            for entry in self._pending:
                if not entry.future.done():
                    entry.future.set_exception(unconfirmed())
            self._pending.clear()
            self._task = None

    async def _poll(self, batch: list[_Pending]) -> None:
        names = list(
            dict.fromkeys(name for e in batch for name in (e.receipt.master_id, e.receipt.asset_id))
        )
        try:
            records = await asyncio.to_thread(_lookup, batch[0].client, names)
        except Exception as exc:
            # The adapter normalizes this transport error independently for each worker.
            for entry in batch:
                if not entry.future.done():
                    entry.future.set_exception(exc)
            return
        now = asyncio.get_running_loop().time()
        checked = missing = 0
        for entry in batch:
            if entry.future.done():
                continue
            try:
                result = _verify(entry, records)
            except Exception as exc:
                entry.future.set_exception(exc)
                continue
            if entry.interval == UPLOAD_HYDRATION_INTERVAL:
                checked += 1
                missing += int(result is None)
            if result is not None:
                entry.future.set_result(result)
            elif now >= entry.deadline:
                entry.future.set_exception(
                    ConfirmationTimeout(
                        "Upload confirmation timed out",
                        code="UploadUnconfirmed",
                    )
                )
            else:
                entry.due = min(now + entry.interval, entry.deadline)
                entry.interval = min(entry.interval * 2, UPLOAD_HYDRATION_MAX_INTERVAL)
        self._learn_delay(checked, missing)

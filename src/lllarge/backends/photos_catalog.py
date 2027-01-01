"""Read-only iCloud Photos catalog for the private PrimarySync zone."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from urllib.parse import quote

from lllarge.backends.photos_http import check_cloud_error, trusted_url
from lllarge.errors import PermanentAssetError, TransientNetworkError

_ZONE = {"zoneName": "PrimarySync", "zoneType": "REGULAR_CUSTOM_ZONE"}
_COUNT_INDEX = "CPLAssetByAssetDateWithoutHiddenOrDeleted"
_LIST_INDEX = "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted"
_KEYS = [
    "masterRef",
    "isDeleted",
    "filenameEnc",
    "assetDate",
    "duration",
    "itemType",
    "resOriginalRes",
    "resOriginalFileType",
    "resOriginalVidComplRes",
    "resOriginalVidComplFileType",
]
_LIMIT = 200


def _incomplete() -> TransientNetworkError:
    # Keep response bodies, signed URLs and file names out of diagnostics.
    return TransientNetworkError("Incomplete iCloud Photos catalog")


def _checked(record: dict) -> dict:
    if not isinstance(record, dict):
        raise _incomplete()
    if record.get("serverErrorCode") is not None and not isinstance(record["serverErrorCode"], str):
        raise _incomplete()
    check_cloud_error(record)
    return record


def _entries(response: dict, key: str = "records") -> list[dict]:
    entries = _checked(response).get(key)
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise _incomplete()
    return entries


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _incomplete()
    return value


def _value(record: dict, key: str):
    fields = record.get("fields")
    if not isinstance(fields, dict):
        raise _incomplete()
    field = fields.get(key, {})
    if not isinstance(field, dict):
        raise _incomplete()
    return field.get("value")


def _master_id(asset: dict) -> str:
    ref = _value(asset, "masterRef")
    if not isinstance(ref, dict):
        raise _incomplete()
    return _text(ref.get("recordName"))


def _filename(master: dict, fallback: str) -> str:
    name = _value(master, "filenameEnc")
    if not isinstance(name, str) or not name:
        return fallback
    if master["fields"]["filenameEnc"].get("type") == "STRING":
        return name
    try:
        return base64.b64decode(name, validate=True).decode("utf-8") or fallback
    except ValueError:
        return fallback


@dataclass(frozen=True, slots=True, repr=False)
class Photo:
    id: str
    master_record: dict
    filename: str
    size: int
    asset_date: datetime | None
    item_type: str
    is_live_photo: bool
    duration_seconds: int | None = None

    def download_url(self, version: str = "original") -> str | None:
        key = {"original": "resOriginalRes", "original_video": "resOriginalVidComplRes"}.get(
            version
        )
        if not key:
            return None
        token = _value(self.master_record, key)
        url = token.get("downloadURL") if isinstance(token, dict) else None
        if not url:
            return None
        return trusted_url(_text(url).replace("${f}", quote(self.filename, safe="")))


def _photo(asset: dict, master: dict) -> Photo:
    name = _text(asset.get("recordName"))
    if _master_id(asset) != master.get("recordName"):
        raise _incomplete()
    # Some resources live on the asset. Do not mutate a master shared by several assets.
    for key in ("resOriginalRes", "resOriginalVidComplRes"):
        if _value(master, key) is None and _value(asset, key) is not None:
            master = {**master, "fields": {**master["fields"], key: asset["fields"][key]}}
    original = _value(master, "resOriginalRes")
    size = original.get("size") if isinstance(original, dict) else None
    if type(size) is not int or size < 0:
        raise _incomplete()
    filename = _filename(master, name)
    kind = _value(master, "itemType") or _value(master, "resOriginalFileType")
    movie = kind in ("com.apple.quicktime-movie", "com.apple.m4v-video", "public.mpeg-4")
    movie = movie or filename.lower().endswith((".mov", ".mp4", ".m4v", ".avi", ".3gp"))
    live = not movie and bool(
        _value(master, "resOriginalVidComplRes") or _value(master, "resOriginalVidComplFileType")
    )
    timestamp = _value(asset, "assetDate")
    try:
        date = datetime.fromtimestamp(timestamp / 1000, UTC) if timestamp is not None else None
    except (OSError, OverflowError, TypeError, ValueError):
        date = None
    duration = _value(asset, "duration") if movie else None
    # CloudKit stores the duration in milliseconds, sometimes as a double.
    seconds = (
        max(1, round(duration / 1000))
        if type(duration) in (int, float) and 0 < duration < 2**63
        else None
    )
    return Photo(name, master, filename, size, date, "movie" if movie else "image", live, seconds)


class PhotosCatalog:
    """Uses the authenticated transport supplied by PhotosAPI."""

    def cloudkit(self, path: str, payload: dict) -> dict:
        raise NotImplementedError

    @property
    def all(self) -> _Album:
        return _Album(self)

    def sync_cursor(self) -> str:
        zones = _entries(self.cloudkit("/zones/list", {}), "zones")
        for zone in zones:
            identity = zone.get("zoneID")
            if isinstance(identity, dict) and identity.get("zoneName") == _ZONE["zoneName"]:
                if _checked(zone).get("deleted"):
                    break
                return _text(zone.get("syncToken"))
        raise _incomplete()

    def _change_page(self, token: str) -> tuple[dict, str]:
        response = self.cloudkit(
            "/changes/zone",
            {
                "zones": [{"zoneID": _ZONE, "syncToken": _text(token), "reverse": False}],
                "resultsLimit": 32,
            },
        )
        zones = _entries(response, "zones")
        if len(zones) != 1:
            raise _incomplete()
        zone = _checked(zones[0])
        identity = zone.get("zoneID")
        if (
            not isinstance(identity, dict)
            or identity.get("zoneName") != _ZONE["zoneName"]
            or zone.get("deleted")
            or zone.get("moreComing") not in (True, False, None)
        ):
            raise _incomplete()
        return zone, _text(zone.get("syncToken"))

    def registration_page(self, cursor: str, checksum: str) -> tuple[str, Iterator[Photo]]:
        """Read one bounded page. Never walk the library to resolve a lost reply."""
        zone, token = self._change_page(cursor)
        return token, _candidates(_entries(zone), {}, {checksum})

    def iter_changes(self, *, since: str, first_page_only: bool = False) -> Iterator[dict]:
        # Any record, including deletions and unfamiliar types, invalidates the snapshot.
        token = _text(since)
        seen = {token}
        while True:
            zone, token = self._change_page(token)
            for record in _entries(zone):
                yield _checked(record)
            if first_page_only or not zone.get("moreComing"):
                return
            if token in seen:
                raise _incomplete()
            seen.add(token)

    def recovery_candidates(
        self,
        ids: dict[str, str],
        cursor: str | None,
        checksums: set[str],
    ) -> Iterator[Photo]:
        """Bounded hints from a registration error, then at most one change page."""
        if ids:
            response = self.cloudkit(
                "/records/lookup",
                {
                    "zoneID": _ZONE,
                    "desiredKeys": _KEYS,
                    "records": [
                        {"recordName": key} for key in dict.fromkeys([*ids, *ids.values()])
                    ],
                },
            )
            yield from _candidates(_entries(response), ids, set())
        if checksums and cursor:
            try:
                page = list(self.iter_changes(since=cursor, first_page_only=True))
            except PermanentAssetError:
                # An expired cursor does not prevent a full, read-only verification.
                return
            yield from _candidates(page, {}, checksums)


def _candidates(
    records: list[dict],
    ids: dict[str, str],
    checksums: set[str],
) -> Iterator[Photo]:
    by_id: dict[str, dict] = {}
    for record in records:
        if record.get("serverErrorCode") in ("NOT_FOUND", "UNKNOWN_ITEM"):
            continue
        _checked(record)
        if record.get("deleted") or not isinstance(record.get("fields"), dict):
            continue
        name = _text(record.get("recordName"))
        if name in by_id:
            return
        if not _value(record, "isDeleted"):
            by_id[name] = record
    for name, asset in by_id.items():
        if asset.get("recordType") != "CPLAsset":
            continue
        ref = _value(asset, "masterRef")
        master_id = ref.get("recordName") if isinstance(ref, dict) else None
        if not isinstance(master_id, str):
            continue
        master = by_id.get(master_id)
        if not master or master.get("recordType") != "CPLMaster":
            continue
        resource = _value(master, "resOriginalRes")
        if not isinstance(resource, dict) or type(resource.get("size")) is not int:
            continue
        checksum = resource.get("fileChecksum")
        if ids.get(name) == master_id or (isinstance(checksum, str) and checksum in checksums):
            yield _photo(asset, master)


class _Album:
    def __init__(self, api: PhotosCatalog):
        self.api = api
        self._count: int | None = None

    def __len__(self) -> int:
        if self._count is None:
            response = self.api.cloudkit(
                "/internal/records/query/batch",
                {
                    "batch": [
                        {
                            "zoneID": _ZONE,
                            "zoneWide": True,
                            "resultsLimit": 1,
                            "query": {
                                "recordType": "HyperionIndexCountLookup",
                                "filterBy": {
                                    "fieldName": "indexCountID",
                                    "comparator": "IN",
                                    "fieldValue": {"type": "STRING_LIST", "value": [_COUNT_INDEX]},
                                },
                            },
                        }
                    ]
                },
            )
            batch = _entries(response, "batch")
            rows = _entries(batch[0]) if len(batch) == 1 else []
            if len(rows) != 1:
                raise _incomplete()
            count = _value(_checked(rows[0]), "itemCount")
            if isinstance(count, str) and count.isdecimal() and len(count) <= 18:
                count = int(count)
            if type(count) is not int or count < 0 or count > 2**63 - 1:
                raise _incomplete()
            self._count = count
        return self._count

    def _lookup(
        self, names: list[str], kind: str, *, keys: list[str] | None = None
    ) -> dict[str, dict]:
        found = {}
        for group in batched(names, 100):
            response = self.api.cloudkit(
                "/records/lookup",
                {
                    "zoneID": _ZONE,
                    "desiredKeys": keys or _KEYS,
                    "records": [{"recordName": name} for name in group],
                },
            )
            records = _entries(response)
            if len(records) != len(group):
                raise _incomplete()
            answered = set()
            for record in records:
                missing = record.get("serverErrorCode") in ("NOT_FOUND", "UNKNOWN_ITEM")
                if not missing:
                    _checked(record)
                name = _text(record.get("recordName"))
                if name not in group or name in answered:
                    raise _incomplete()
                answered.add(name)
                if missing or record.get("deleted"):
                    continue
                if record.get("recordType") != kind:
                    raise _incomplete()
                if not _value(record, "isDeleted"):
                    found[name] = record
        return found

    def media_records(self, names: list[str], keys: list[str]) -> dict[str, tuple[dict, dict]]:
        """Resolve only visible IDs. Keep derivative URLs out of the catalog scan."""
        assets = self._lookup(names, "CPLAsset", keys=keys)
        refs = {
            name: _master_id(asset)
            for name, asset in assets.items()
            if not _value(asset, "isHidden")
        }
        masters = self._lookup(list(dict.fromkeys(refs.values())), "CPLMaster", keys=keys)
        return {
            name: (assets[name], masters[ref])
            for name, ref in refs.items()
            if ref in masters and not _value(masters[ref], "isHidden")
        }

    def get(self, asset_id: str) -> Photo | None:
        asset = self._lookup([asset_id], "CPLAsset").get(asset_id)
        if asset is None:
            return None
        master_id = _master_id(asset)
        master = self._lookup([master_id], "CPLMaster").get(master_id)
        if not master:
            raise _incomplete()
        return _photo(asset, master)

    def _page(self, rank: int) -> list[dict]:
        filters = [
            {"fieldName": key, "comparator": "EQUALS", "fieldValue": {"type": kind, "value": val}}
            for key, kind, val in (
                ("startRank", "INT64", rank),
                ("direction", "STRING", "ASCENDING"),
            )
        ]
        return _entries(
            self.api.cloudkit(
                "/records/query",
                {
                    "zoneID": _ZONE,
                    "desiredKeys": _KEYS,
                    "resultsLimit": _LIMIT,
                    "query": {"recordType": _LIST_INDEX, "filterBy": filters},
                },
            )
        )

    def __iter__(self) -> Iterator[Photo]:
        expected = len(self)
        rank = 0
        previous_ids: set[str] = set()
        previous_masters: dict[str, dict] = {}
        while True:
            records = self._page(rank)
            if not records:
                if rank != expected:
                    raise _incomplete()
                return
            assets, masters = {}, {}
            for record in records:
                if _checked(record).get("deleted") or _value(record, "isDeleted"):
                    raise _incomplete()
                key = _text(record.get("recordName"))
                kind = record.get("recordType")
                if kind == "CPLAsset" and key not in assets and key not in previous_ids:
                    assets[key] = record
                elif kind == "CPLMaster" and key not in masters:
                    masters[key] = record
                else:
                    raise _incomplete()
            # Rank advances by assets. One original can back several photos across pages.
            if not assets or rank + len(assets) > expected:
                raise _incomplete()
            needed = {_master_id(asset) for asset in assets.values()}
            for name in needed - masters.keys():
                if name in previous_masters:
                    masters[name] = previous_masters[name]
            masters.update(self._lookup(sorted(needed - masters.keys()), "CPLMaster"))
            if not needed <= masters.keys():
                raise _incomplete()
            for asset in assets.values():
                yield _photo(asset, masters[_master_id(asset)])
            rank += len(assets)
            # SQLite's staging index enforces global uniqueness without retaining every ID.
            previous_ids, previous_masters = set(assets), masters

"""Additive operations in the private Photos library, verified by record ID."""

from __future__ import annotations

import base64
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from itertools import batched
from uuid import NAMESPACE_URL, uuid5

from lllarge.backends.photos_catalog import (
    _LIMIT,
    _ZONE,
    _checked,
    _entries,
    _incomplete,
    _text,
    _value,
)
from lllarge.errors import PermanentAssetError


def _filter(name: str, value: str | int) -> dict:
    return {
        "fieldName": name,
        "comparator": "EQUALS",
        "fieldValue": {"type": "STRING" if isinstance(value, str) else "INT64", "value": value},
    }


def _flag(record: dict, field: str) -> bool:
    value = _value(record, field)
    if (
        type(value) is not int
        or value not in (0, 1)
        or record["fields"][field].get("type") not in (None, "INT64")
    ):
        raise PermanentAssetError("Unknown Photos flag")
    return bool(value)


_MAX_POSITION = (1 << 53) - 1 - 1024
_ALBUM_FIELDS = ["albumNameEnc", "albumType", "isDeleted", "isExpunged", "position"]
_RELATION_FIELDS = ["itemId", "containerId", "position", "isDeleted"]


def _album_label(record: dict) -> str:
    try:
        encoded = _text(_value(record, "albumNameEnc"))
        return _text(base64.b64decode(encoded, validate=True).decode())
    except ValueError:
        raise _incomplete() from None


def _relation_id(album: str, asset: str) -> str:
    for value in (album, asset):
        if not _text(value).isprintable() or value.startswith("----") or "-IN-" in value:
            raise PermanentAssetError("Invalid Photos record ID")
    key = f"{asset}-IN-{album}"
    if len(key.encode()) > 255 or album == asset:
        raise PermanentAssetError("Invalid Photos relation ID")
    return key


def _position(record: dict) -> int:
    position = _value(record, "position")
    if position is None:
        return 0
    if type(position) is not int or not -(1 << 53) < position < (1 << 53):
        raise _incomplete()
    return position


class PhotosLibrary:
    def __init__(
        self,
        request: Callable[[str, dict], dict],
        *,
        account: str | None = None,
        positions: OrderedDict[str, int] | None = None,
    ):
        self.request = request
        self.account = account
        self.positions = positions if positions is not None else OrderedDict()

    def _album_page_records(self, parent: str | None) -> Iterator[dict]:
        query: dict = {"recordType": "CPLAlbumByPositionLive"}
        if parent is not None:
            query["filterBy"] = [_filter("parentId", parent)]
        payload = {
            "zoneID": _ZONE,
            "query": query,
            "desiredKeys": _ALBUM_FIELDS,
            "resultsLimit": _LIMIT,
        }
        markers: set[str] = set()
        while True:
            page = self.request("/records/query", payload)
            for record in _entries(page):
                key = _text(_checked(record).get("recordName"))
                if (
                    not key.startswith("----")
                    and not record.get("deleted")
                    and not _value(record, "isDeleted")
                    and not _value(record, "isExpunged")
                ):
                    yield record
            marker = page.get("continuationMarker")
            if marker is None:
                return
            if _text(marker) in markers:
                raise _incomplete()
            markers.add(marker)
            payload["continuationMarker"] = marker

    def list_albums(self) -> dict[str, str]:
        """Preserve distinct record IDs, including albums with identical names."""
        albums: dict[str, str] = {}
        folders: deque[tuple[str | None, str]] = deque([(None, "")])
        visited = set()
        while folders:
            parent, prefix = folders.popleft()
            for record in self._album_page_records(parent):
                key = record["recordName"]
                if key in visited or not _value(record, "albumNameEnc"):
                    continue
                visited.add(key)
                kind = _value(record, "albumType")
                if kind == 3:
                    folders.append((key, prefix + _album_label(record) + "/"))
                elif kind in (None, 0):
                    albums[key] = prefix + _album_label(record)
        return albums

    def _lookup(self, expected: dict[str, str], fields: list[str]) -> dict[str, dict]:
        """Only an explicit not-found result proves that a record is absent."""
        response = self.request(
            "/records/lookup",
            {
                "zoneID": _ZONE,
                "records": [{"recordName": key} for key in expected],
                "desiredKeys": fields,
            },
        )
        seen = set()
        found = {}
        for record in _entries(response):
            key = _text(record.get("recordName"))
            zone = record.get("zoneID", _ZONE)
            if (
                key not in expected
                or key in seen
                or not isinstance(zone, dict)
                or zone.get("zoneName") != _ZONE["zoneName"]
            ):
                raise _incomplete()
            seen.add(key)
            if record.get("serverErrorCode") in ("NOT_FOUND", "UNKNOWN_ITEM"):
                continue
            if _checked(record).get("recordType") != expected[key]:
                raise _incomplete()
            if record.get("deleted") or _value(record, "isDeleted") or _value(record, "isExpunged"):
                raise PermanentAssetError("Removed Photos record")
            if expected[key] == "CPLAlbum":
                kind = _value(record, "albumType")
                if type(kind) is not int or kind != 0:
                    raise PermanentAssetError("Not a personal Photos album")
            if expected[key] == "CPLAsset" and (
                _flag(record, "isHidden") or _flag(record, "isDeleted")
            ):
                raise PermanentAssetError("Ineligible Photos asset")
            found[key] = record
        if len(seen) != len(expected):
            raise _incomplete()
        return found

    def _create(self, key: str, kind: str, values: dict) -> None:
        # Only create. Never overwrite or revive a record if another device changed it.
        result = self.request(
            "/records/modify",
            {
                "zoneID": _ZONE,
                "atomic": True,
                "operations": [
                    {
                        "operationType": "create",
                        "record": {
                            "recordName": key,
                            "recordType": kind,
                            "fields": {k: {"value": v} for k, v in values.items()},
                        },
                    }
                ],
            },
        )
        records = _entries(result)
        if (
            len(records) != 1
            or _checked(records[0]).get("recordName") != key
            or records[0].get("recordType", kind) != kind
            or records[0].get("deleted")
        ):
            raise _incomplete()

    def _album_id(self, key: str) -> str:
        if not self.account or not key.strip():
            raise PermanentAssetError("Missing Photos album operation identity")
        return str(uuid5(NAMESPACE_URL, f"lllarge/album/v1/{self.account}/{key}")).upper()

    def find_created_album(self, key: str) -> str | None:
        album = self._album_id(key)
        found = self._lookup({album: "CPLAlbum"}, _ALBUM_FIELDS)
        return album if album in found else None

    def create_album(self, name: str, key: str) -> str:
        if not name.strip() or len(name) > 255 or any(ord(ch) < 32 for ch in name):
            raise PermanentAssetError("Invalid album name")
        album = self._album_id(key)
        expected = {album: "CPLAlbum"}
        existing = self._lookup(expected, _ALBUM_FIELDS)
        if not existing:
            first = min((_position(r) for r in self._album_page_records(None)), default=None)
            position = _MAX_POSITION if first is None else max(0, first - 2)
            self._create(
                album,
                "CPLAlbum",
                {
                    "albumNameEnc": base64.b64encode(name.encode()).decode("ascii"),
                    "albumType": 0,
                    "isDeleted": 0,
                    "isExpunged": 0,
                    "position": position,
                    "sortAscending": 1,
                    "sortType": 1,
                },
            )
            existing = self._lookup(expected, _ALBUM_FIELDS)
            if not existing:
                raise _incomplete()
            self._remember_position(album, 1024)
        if _album_label(existing[album]) != name:
            raise PermanentAssetError("Photos album identity changed")
        return album

    def album_contains(self, album_id: str, asset_id: str) -> bool:
        """Check the exact relation, including both ends, without scanning an album."""
        key = _relation_id(album_id, asset_id)
        found = self._lookup(
            {album_id: "CPLAlbum", asset_id: "CPLAsset", key: "CPLContainerRelation"},
            ["albumType", "isHidden", "isExpunged", *_RELATION_FIELDS],
        )
        if album_id not in found or asset_id not in found:
            raise PermanentAssetError("Missing album or asset")
        if key not in found:
            return False
        relation = found[key]
        if _value(relation, "itemId") != asset_id or _value(relation, "containerId") != album_id:
            raise _incomplete()
        return True

    def _remember_position(self, album_id: str, position: int) -> None:
        self.positions[album_id] = position
        self.positions.move_to_end(album_id)
        if len(self.positions) > 256:
            self.positions.popitem(last=False)

    def _last_position(self, album_id: str) -> int:
        # Only once per existing album in a run. Read positions, never media or URLs.
        if album_id in self.positions:
            return self.positions[album_id]
        last = 1024
        rank = 0
        starts: set[str] = set()
        while True:
            query = {
                "recordType": "CPLContainerRelationLiveByAssetDate",
                "filterBy": [
                    _filter("startRank", rank),
                    _filter("direction", "ASCENDING"),
                    _filter("parentId", album_id),
                ],
            }
            page = self.request(
                "/records/query",
                {
                    "zoneID": _ZONE,
                    "query": query,
                    "desiredKeys": _RELATION_FIELDS,
                    "resultsLimit": _LIMIT,
                },
            )
            members = {}
            links = set()
            for record in _entries(page):
                kind = _checked(record).get("recordType")
                if kind == "CPLAsset":
                    key = _relation_id(album_id, _text(record.get("recordName")))
                    members[key] = "CPLContainerRelation"
                elif kind == "CPLContainerRelation" and not _value(record, "isDeleted"):
                    if _value(record, "containerId") != album_id:
                        raise _incomplete()
                    links.add(_text(record.get("recordName")))
                    last = max(last, _position(record))
            if not members:
                return last
            first = next(iter(members))
            if first in starts:
                raise _incomplete()
            starts.add(first)
            for group in batched(members.keys() - links, 100):
                rows = self._lookup(dict.fromkeys(group, "CPLContainerRelation"), _RELATION_FIELDS)
                if len(rows) != len(group):
                    raise _incomplete()
                for row in rows.values():
                    if _value(row, "containerId") != album_id:
                        raise _incomplete()
                    last = max(last, _position(row))
            rank += len(members)

    def add_to_album(self, album_id: str, asset_id: str) -> None:
        if self.album_contains(album_id, asset_id):
            return
        scanned = album_id not in self.positions
        position = min(self._last_position(album_id) + 1024, _MAX_POSITION)
        # A first visit to a large existing album may have required several pages.
        if scanned and self.album_contains(album_id, asset_id):
            return
        # Reserve the slot before a possible lost reply. A gap is harmless.
        self._remember_position(album_id, position)
        self._create(
            _relation_id(album_id, asset_id),
            "CPLContainerRelation",
            {
                "itemId": asset_id,
                "containerId": album_id,
                "position": position,
            },
        )
        if not self.album_contains(album_id, asset_id):
            raise _incomplete()

    def _favorite_record(self, asset_id: str) -> dict:
        response = self.request(
            "/records/lookup",
            {
                "zoneID": _ZONE,
                "records": [{"recordName": _text(asset_id)}],
                "desiredKeys": ["isFavorite", "isHidden", "isDeleted"],
            },
        )
        records = _entries(response)
        if len(records) != 1:
            raise _incomplete()
        asset = _checked(records[0])
        zone = asset.get("zoneID", _ZONE)
        if (
            asset.get("recordName") != asset_id
            or asset.get("recordType") != "CPLAsset"
            or not isinstance(zone, dict)
            or zone.get("zoneName") != _ZONE["zoneName"]
            or asset.get("deleted")
            or _flag(asset, "isDeleted")
            or _flag(asset, "isHidden")
        ):
            raise PermanentAssetError("Ineligible Photos asset")
        return asset

    def is_favorite(self, asset_id: str) -> bool:
        return _flag(self._favorite_record(asset_id), "isFavorite")

    def mark_favorite(self, asset_id: str) -> None:
        # Never toggle, force-update, replay a timed-out write or copy unrelated
        # fields. A retry always starts by reading the current state and version.
        asset = self._favorite_record(asset_id)
        if _flag(asset, "isFavorite"):
            return
        tag = asset.get("recordChangeTag")
        if not isinstance(tag, str) or not tag.strip():
            raise PermanentAssetError("Missing Photos record version")
        record = {
            "recordType": "CPLAsset",
            "recordName": asset_id,
            "recordChangeTag": tag,
            "fields": {"isFavorite": {"value": 1}},
        }
        result = self.request(
            "/records/modify",
            {
                "zoneID": _ZONE,
                "atomic": True,
                "desiredKeys": ["isFavorite"],
                "operations": [{"operationType": "update", "record": record}],
            },
        )
        records = _entries(result)
        if len(records) != 1 or _checked(records[0]).get("recordName") != asset_id:
            raise _incomplete()
        if not self.is_favorite(asset_id):
            raise PermanentAssetError(
                "Favorite change was not confirmed", code="FavoriteUnconfirmed"
            )

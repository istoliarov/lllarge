"""iCloud album requests on an isolated fake CloudKit endpoint."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import UUID

import pytest
import requests

from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.photos_api import PhotosAPI
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    TransientNetworkError,
)


def _record(key, kind, **fields):
    return {
        "recordName": key,
        "recordType": kind,
        "fields": {k: {"value": v} for k, v in fields.items()},
    }


def _album(key, name, at=2048):
    return _record(
        key,
        "CPLAlbum",
        albumType=0,
        position=at,
        isDeleted=0,
        albumNameEnc=base64.b64encode(name.encode()).decode("ascii"),
    )


class _Wire(requests.adapters.BaseAdapter):
    def __init__(self):
        self.records = {k: _record(k, "CPLAsset", isHidden=0, isDeleted=0) for k in ("a", "b", "c")}
        self.writes = []
        self.pages = 0
        self.fault = ""

    def send(self, request, **kwargs):
        url = urlparse(request.url)
        assert url.hostname == "synthetic.icloud.com"
        prefix = "/database/1/com.apple.photos.cloud/production/private/records/"
        assert url.path.startswith(prefix) and request.method == "POST"
        action = url.path.removeprefix(prefix)
        payload = json.loads(request.body)
        assert payload["zoneID"]["zoneName"] == "PrimarySync"
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"records": self.route(action, payload)}).encode()
        return response

    def close(self):
        pass

    def route(self, action, payload):
        if action == "lookup":
            records = [
                self.records.get(r["recordName"], {**r, "serverErrorCode": "NOT_FOUND"})
                for r in reversed(payload["records"])
            ]
            if self.fault == "incomplete":
                return records[:-1]
            if self.fault == "duplicate":
                return [*records, records[0]]
            return records
        if action == "query":
            query = payload["query"]
            if query["recordType"] == "CPLAlbumByPositionLive":
                return [r for r in self.records.values() if r["recordType"] == "CPLAlbum"]
            assert query["recordType"] == "CPLContainerRelationLiveByAssetDate"
            filters = {row["fieldName"]: row["fieldValue"]["value"] for row in query["filterBy"]}
            self.pages += 1
            return [
                self.records[r["fields"]["itemId"]["value"]]
                for r in self.records.values()
                if r["recordType"] == "CPLContainerRelation"
                and r["fields"]["containerId"]["value"] == filters["parentId"]
            ][filters["startRank"] :]
        assert action == "modify"
        assert payload["atomic"] is True
        (operation,) = payload["operations"]
        assert operation["operationType"] == "create"
        created = operation["record"]
        assert created["recordType"] in ("CPLAlbum", "CPLContainerRelation")
        key = created["recordName"]
        assert key not in self.records
        self.writes.append(key)
        if self.fault == "throttle":
            return [{"serverErrorCode": "THROTTLED", "retryAfter": "12"}]
        if self.fault == "conflict":
            return [{"serverErrorCode": "CONFLICT"}]
        if self.fault != "ignored":
            self.records[key] = created
        if self.fault == "lost":
            raise requests.Timeout("response lost")
        return [created]


@pytest.fixture
def wire():
    with requests.Session() as session:
        session.trust_env = False
        session.adapters.clear()
        service = _Wire()
        session.mount("https://", service)
        service.session = session
        yield service


def _backend(tmp_path, wire, account="first"):
    backend = ICloudPhotosBackend(tmp_path / "session")
    backend._account_hint = account
    photos = PhotosAPI(
        session=wire.session,
        params={},
        webservices={"ckdatabasews": {"url": "https://synthetic.icloud.com"}},
    )
    backend._api = SimpleNamespace(photos=photos, requires_2fa=False, is_trusted_session=True)
    return backend


async def test_album_creation_and_verified_membership_on_real_transport(tmp_path, wire):
    backend = _backend(tmp_path, wire)
    name = "Лето 🏖"
    wire.records["prior"] = _album("prior", name)
    album = await backend.create_album(name, "key")
    assert UUID(album).version == 5
    assert await backend.list_albums() == {"prior": name, album: name}
    fields = wire.records[album]["fields"]
    assert base64.b64decode(fields["albumNameEnc"]["value"]).decode() == name
    assert fields["position"]["value"] == 2046
    assert fields["albumType"]["value"] == 0
    assert not await backend.album_contains(album, "a")
    await backend.add_to_album(album, "a")
    assert await backend.album_contains(album, "a")
    assert not await backend.album_contains("prior", "a")
    await backend.add_to_album(album, "a")
    assert wire.writes == [album, f"a-IN-{album}"]
    assert wire.records[f"a-IN-{album}"] == _record(
        f"a-IN-{album}", "CPLContainerRelation", containerId=album, itemId="a", position=2048
    )
    assert wire.pages == 0


async def test_recovery_reuses_ids_across_restarts_and_never_matches_by_name(tmp_path, wire):
    backend = _backend(tmp_path, wire)
    wire.fault = "lost"
    with pytest.raises(TransientNetworkError):
        await backend.create_album("Summer", "same")
    (album,) = wire.writes
    restarted = _backend(tmp_path, wire)
    assert await restarted.find_created_album("same") == album
    assert await restarted.create_album("Summer", "same") == album
    assert await _backend(tmp_path, wire, "second").find_created_album("same") is None
    assert await restarted.find_created_album("another") is None
    with pytest.raises(PermanentAssetError):
        await restarted.create_album("Winter", "same")
    with pytest.raises(TransientNetworkError):
        await restarted.add_to_album(album, "a")
    resumed = _backend(tmp_path, wire)
    await resumed.add_to_album(album, "a")
    assert await resumed.album_contains(album, "a")
    assert wire.writes == [album, f"a-IN-{album}"]


async def test_append_scans_existing_positions_only_once(tmp_path, wire):
    backend = _backend(tmp_path, wire)
    wire.records["existing"] = _album("existing", "Summer")
    wire.records["a-IN-existing"] = _record(
        "a-IN-existing", "CPLContainerRelation", containerId="existing", itemId="a", position=12800
    )
    await asyncio.gather(
        backend.add_to_album("existing", "b"), backend.add_to_album("existing", "c")
    )
    assert wire.pages == 2
    assert sorted(wire.records[key]["fields"]["position"]["value"] for key in wire.writes) == [
        12800 + 1024,
        12800 + 2048,
    ]
    assert wire.records["a-IN-existing"]["fields"]["position"]["value"] == 12800


@pytest.mark.parametrize("fault", ["ignored", "conflict", "throttle"])
@pytest.mark.parametrize("kind", ["album", "relation"])
async def test_no_acknowledgement_without_read_back(tmp_path, wire, kind, fault):
    wire.fault = fault
    backend = _backend(tmp_path, wire)
    wire.records["existing"] = _album("existing", "Summer")
    error = {
        "ignored": TransientNetworkError,
        "conflict": PermanentAssetError,
        "throttle": RateLimitError,
    }[fault]
    with pytest.raises(error) as raised:
        if kind == "album":
            await backend.create_album("New", "new")
        else:
            await backend.add_to_album("existing", "a")
    if fault == "throttle":
        assert raised.value.retry_after == 12
    assert len(wire.writes) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "unknown_album",
        "unknown_asset",
        "wrong_zone",
        "hidden",
        "deleted_album",
        "deleted_relation",
        "wrong_relation",
        "folder",
        "master",
        "incomplete",
        "duplicate",
    ],
)
async def test_no_write_to_ambiguous_removed_or_nonpersonal_records(tmp_path, wire, fault):
    backend = _backend(tmp_path, wire)
    album = wire.records["existing"] = _album("existing", "Test")
    if fault == "unknown_album":
        del wire.records["existing"]
    elif fault == "unknown_asset":
        del wire.records["a"]
    elif fault == "wrong_zone":
        album["zoneID"] = {"zoneName": "Different"}
    elif fault == "hidden":
        wire.records["a"]["fields"]["isHidden"]["value"] = 1
    elif fault == "deleted_album":
        album["fields"]["isDeleted"]["value"] = 1
    elif fault == "folder":
        album["fields"]["albumType"]["value"] = 3
    elif fault == "master":
        wire.records["a"]["recordType"] = "CPLMaster"
    elif fault in ("deleted_relation", "wrong_relation"):
        wire.records["a-IN-existing"] = _record(
            "a-IN-existing",
            "CPLContainerRelation",
            containerId="existing",
            itemId="b" if fault == "wrong_relation" else "a",
            isDeleted=int(fault == "deleted_relation"),
        )
    else:
        wire.fault = fault
    with pytest.raises((TransientNetworkError, PermanentAssetError)):
        await backend.add_to_album("existing", "a")
    assert not wire.writes


async def test_session_change_between_lookup_and_create(tmp_path, wire):
    backend = _backend(tmp_path, wire)
    route = wire.route

    def interrupted(action, payload):
        backend._api = None
        return route(action, payload)

    wire.route = interrupted
    with pytest.raises(AuthExpiredError):
        await backend.create_album("Test", "key")
    assert not wire.writes


async def test_session_change_while_queued_never_submits_to_new_account(tmp_path, wire):
    backend = _backend(tmp_path, wire)
    async with backend._album_lock:
        pending = asyncio.create_task(backend.create_album("Test", "key"))
        await asyncio.sleep(0)
        backend._api = _backend(tmp_path, wire, "second")._api
        backend._account_hint = "second"
    with pytest.raises(AuthExpiredError):
        await pending
    assert not wire.writes


async def test_lost_reply_does_not_reuse_an_album_position(tmp_path, wire):
    backend = _backend(tmp_path, wire)
    album = await backend.create_album("Test", "key")
    wire.fault = "lost"
    with pytest.raises(TransientNetworkError):
        await backend.add_to_album(album, "a")
    wire.fault = ""
    await backend.add_to_album(album, "a")
    await backend.add_to_album(album, "b")
    assert wire.writes == [album, f"a-IN-{album}", f"b-IN-{album}"]
    assert [wire.records[key]["fields"]["position"]["value"] for key in wire.writes[1:]] == [
        2048,
        3072,
    ]

"""Synthetic CloudKit responses only. No account, assets or network are needed."""

import base64
from datetime import UTC, datetime
from urllib.parse import quote

import pytest

from lllarge.backends.photos_catalog import PhotosCatalog
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    ServiceUnavailableError,
    TransientNetworkError,
)


class _Catalog(PhotosCatalog):
    def __init__(self, *responses: dict):
        self.responses = iter(responses)
        self.calls: list[tuple[str, dict]] = []

    def cloudkit(self, path: str, payload: dict) -> dict:
        self.calls.append((path, payload))
        return next(self.responses)


def _count(n: int) -> dict:
    return {"batch": [{"records": [{"fields": {"itemCount": {"value": n}}}]}]}


def _asset(name: str = "a", master: str = "m") -> dict:
    return {
        "recordName": name,
        "recordType": "CPLAsset",
        "fields": {
            "masterRef": {"value": {"recordName": master}},
            "assetDate": {"value": 1234000},
        },
    }


def _master(name: str = "m") -> dict:
    return {
        "recordName": name,
        "recordType": "CPLMaster",
        "fields": {
            "filenameEnc": {
                "type": "ENCRYPTED_BYTES",
                "value": base64.b64encode("кадр 01.heic".encode()).decode(),
            },
            "resOriginalRes": {
                "value": {
                    "size": 1250,
                    "fileChecksum": "digest",
                    "downloadURL": "https://example.icloud-content.com/path/${f}",
                }
            },
        },
    }


def test_short_pages_shared_masters_and_missing_original_lookup():
    catalog = _Catalog(
        _count(4),
        {"records": [_asset(), _asset("b"), _master()]},
        {"records": [_asset("c"), _asset("d", "other")]},
        {"records": [_master("other")]},
        {"records": []},
    )
    album = catalog.all
    photos = list(album)
    assert len(album) == 4
    assert [photo.id for photo in photos] == ["a", "b", "c", "d"]
    assert photos[0].master_record is photos[2].master_record
    assert photos[3].master_record["recordName"] == "other"
    assert photos[0].filename == "кадр 01.heic"
    assert photos[0].asset_date == datetime.fromtimestamp(1234, UTC)
    assert photos[0].size == 1250
    assert photos[0].download_url() == (
        "https://example.icloud-content.com/path/" + quote("кадр 01.heic")
    )
    assert photos[0].download_url("original_video") is None
    assert [path for path, _ in catalog.calls] == [
        "/internal/records/query/batch",
        "/records/query",
        "/records/query",
        "/records/lookup",
        "/records/query",
    ]
    assert catalog.calls[3][1]["records"] == [{"recordName": "other"}]
    pages = [request for path, request in catalog.calls if path == "/records/query"]
    assert all(p["zoneID"]["zoneName"] == "PrimarySync" for p in pages)
    assert all(p["resultsLimit"] == 200 and "resOriginalRes" in p["desiredKeys"] for p in pages)
    assert [
        f["fieldValue"]["value"]
        for p in pages
        for f in p["query"]["filterBy"]
        if f["fieldName"] == "startRank"
    ] == [0, 2, 4]


def test_single_live_photo_by_id_and_resource_isolation():
    master = _master()
    asset = _asset()
    asset["fields"]["resOriginalVidComplRes"] = {
        "value": {
            "size": 2048,
            "fileChecksum": "video",
            "downloadURL": "https://example.icloud.com/v",
        }
    }
    catalog = _Catalog({"records": [asset]}, {"records": [master]})
    photo = catalog.all.get("a")
    assert photo is not None and photo.is_live_photo
    assert photo.download_url("original_video") == "https://example.icloud.com/v"
    assert photo.master_record["fields"]["resOriginalVidComplRes"]["value"]["size"] == 2048
    assert "resOriginalVidComplRes" not in master["fields"]
    assert [path for path, _ in catalog.calls] == ["/records/lookup", "/records/lookup"]
    assert [p["records"][0]["recordName"] for _, p in catalog.calls] == ["a", "m"]


def test_movie_and_untrusted_url():
    master = _master()
    master["fields"]["filenameEnc"] = {"type": "STRING", "value": "clip.MOV"}
    master["fields"]["resOriginalRes"]["value"]["downloadURL"] = "https://icloud.com.invalid/x"
    photo = _Catalog({"records": [_asset()]}, {"records": [master]}).all.get("a")
    assert photo and photo.item_type == "movie" and not photo.is_live_photo
    assert photo.filename == "clip.MOV"
    with pytest.raises(PermanentAssetError):
        photo.download_url()


def test_get_deleted_and_unrelated_records():
    missing = {"recordName": "a", "serverErrorCode": "NOT_FOUND"}
    assert _Catalog({"records": [missing]}).all.get("a") is None
    with pytest.raises(TransientNetworkError):
        _Catalog({"records": [_asset("someone-else")]}).all.get("a")


def test_empty_catalog():
    assert list(_Catalog(_count(0), {"records": []}).all) == []


def test_large_catalog_is_lazy_and_advances_by_asset_count():
    class _Large(PhotosCatalog):
        rank = 0

        def cloudkit(self, path: str, payload: dict) -> dict:
            if path == "/internal/records/query/batch":
                return _count(14_000)
            assert path == "/records/query"
            filters = payload["query"]["filterBy"]
            values = {f["fieldName"]: f["fieldValue"]["value"] for f in filters}
            assert values == {"startRank": self.rank, "direction": "ASCENDING"}
            end = min(self.rank + payload["resultsLimit"] // 2, 14_000)
            records = []
            for i in range(self.rank, end):
                records.extend([_asset(f"a{i}", f"m{i}"), _master(f"m{i}")])
            self.rank = end
            return {"records": records}

    catalog = _Large()
    stream = iter(catalog.all)
    assert catalog.rank == 0
    assert next(stream).id == "a0"
    assert catalog.rank == 100
    for i in range(1, 14_000):
        assert next(stream).id == f"a{i}"
    assert next(stream, None) is None


@pytest.mark.parametrize(
    "responses",
    [
        ({"batch": []},),
        (_count(1), {}),
        (_count(1), {"records": []}),
        (_count(1), {"records": [_master()]}),
        (_count(1), {"records": [_asset()]}, {"records": []}),
        (_count(1), {"records": [_asset(), _asset("b"), _master()]}),
        (_count(2), {"records": [_asset(), _master()]}, {"records": []}),
        (_count(2), {"records": [_asset(), _master()]}, {"records": [_asset(), _master()]}),
        (_count(0), {"records": [_asset(), _master()]}),
    ],
)
def test_incomplete_listing_never_publishes_as_success(responses):
    with pytest.raises(TransientNetworkError):
        list(_Catalog(*responses).all)


def _zone(token: str, records: list, more: bool = False) -> dict:
    return {
        "zones": [
            {
                "zoneID": {"zoneName": "PrimarySync"},
                "syncToken": token,
                "records": records,
                "moreComing": more,
            }
        ]
    }


def test_cursor_and_empty_intermediate_change_page():
    zones = _zone("first", [])
    zones["zones"].insert(0, {"zoneID": {"zoneName": "other"}, "syncToken": "other"})
    removed = {"recordName": "a", "deleted": True}
    catalog = _Catalog(zones, _zone("next", [], True), _zone("last", [removed]))
    assert list(catalog.iter_changes(since=catalog.sync_cursor())) == [removed]
    assert catalog.calls[0] == ("/zones/list", {})
    assert [p["zones"][0]["syncToken"] for _, p in catalog.calls[1:]] == ["first", "next"]
    assert list(_Catalog(_zone("first", [])).iter_changes(since="first")) == []


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"zones": []}, TransientNetworkError),
        (_zone("first", [], True), TransientNetworkError),
        ({"zones": [{"serverErrorCode": "THROTTLED"}]}, RateLimitError),
        ({"zones": [{"serverErrorCode": "SERVICE_UNAVAILABLE"}]}, ServiceUnavailableError),
        ({"zones": [{"serverErrorCode": "AUTHENTICATION_REQUIRED"}]}, RateLimitError),
        ({"zones": [{"serverErrorCode": "AUTHENTICATION_FAILED"}]}, AuthExpiredError),
    ],
)
def test_failed_cursor_check_cannot_validate_snapshot(response, error):
    with pytest.raises(error):
        list(_Catalog(response).iter_changes(since="first"))


def test_lookup_preserves_per_record_retry_after():
    catalog = _Catalog({"records": [{"serverErrorCode": "THROTTLED", "retryAfter": 17}]})
    with pytest.raises(RateLimitError) as caught:
        catalog.all.get("a")
    assert caught.value.retry_after == 17

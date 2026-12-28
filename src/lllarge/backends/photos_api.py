"""Private Photos transport. One streamed write per registration, no automatic POST replay."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import requests

from lllarge.backends.base import UploadReceipt
from lllarge.backends.confirmations import unconfirmed
from lllarge.backends.photos_catalog import PhotosCatalog
from lllarge.backends.photos_http import (
    check_cloud_error,
    check_status,
    parse_retry_after,
    trusted_url,
)
from lllarge.errors import AuthExpiredError, PermanentAssetError, TransientNetworkError

_ZONE = {"zoneName": "PrimarySync", "zoneType": "REGULAR_CUSTOM_ZONE"}
_DATABASE = "/database/1/com.apple.photos.cloud/production/private"


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise TransientNetworkError("Unexpected iCloud response")
    check_cloud_error(value)
    return value


def _registration(result: Any) -> UploadReceipt:
    if not isinstance(result, list) or len(result) != 1:
        raise unconfirmed()
    item = _object(result[0])
    reply = _object(item.get("response") or {})
    status = reply.get("status", 200)
    if type(status) is not int:
        raise unconfirmed()
    if status != 409:  # Existing copies also require the same independent verification.
        check_status(status, parse_retry_after(str(reply.get("retryAfter", ""))))
    master, asset = item.get("cplMaster"), item.get("cplAsset")
    if not all(isinstance(s, str) and s.strip() and s == s.strip() for s in (master, asset)):
        raise unconfirmed()
    if master == asset:
        raise unconfirmed()
    return UploadReceipt(master, asset)


class PhotosAPI(PhotosCatalog):
    def __init__(self, *, session: requests.Session, webservices: dict, params: dict) -> None:
        self.session = session
        self._services = webservices
        self._params = {**params, "remapEnums": True, "getCurrentSyncToken": True}

    def _service(self, name: str) -> str:
        info = self._services.get(name)
        if not isinstance(info, dict) or not info.get("url"):
            raise AuthExpiredError(
                "Missing iCloud web service", http_status=403,
                user_message="Проверьте доступ к данным iCloud через веб и войдите заново.",
            )
        return trusted_url(info["url"]).rstrip("/")

    def _post(self, url: str, **kwargs: Any) -> Any:
        with self.session.post(
            trusted_url(url), timeout=(15, 120), allow_redirects=False, **kwargs,
        ) as response:
            delay = parse_retry_after(response.headers.get("Retry-After"))
            check_status(response.status_code, delay)
            try:
                return response.json()
            except ValueError:
                raise TransientNetworkError("Invalid iCloud response") from None

    def cloudkit(self, path: str, payload: dict) -> dict:
        url = self._service("ckdatabasews") + _DATABASE + path
        return _object(self._post(
            url, params=self._params, json=payload, headers={"Content-Type": "text/plain"},
        ))

    def lookup(self, *, record_names: list[str]) -> list[dict]:
        response = self.cloudkit("/records/lookup", {
            "records": [{"recordName": name} for name in record_names],
            "zoneID": _ZONE,
            "desiredKeys": ["masterRef", "resOriginalRes", "isDeleted"],
        })
        records = response.get("records")
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise TransientNetworkError("Invalid iCloud lookup")
        return records

    def upload_file(self, path: Path) -> UploadReceipt:
        self._service("ckdatabasews")  # Require both endpoints before writing any bytes.
        base = self._service("photosupload") + "/photosupload/"
        group = str(uuid4())
        stat = path.stat()
        zone = _ZONE["zoneName"]
        reserved = _object(self._post(base + "createUploadUrl", params=self._params, json={
            "zoneName": zone, "assets": {group: stat.st_size},
        }))
        url = trusted_url(_object(reserved.get("uploadUrls")).get(group))
        with path.open("rb") as source:
            response = _object(self._post(url, data=source))
            if source.tell() != stat.st_size:
                raise TransientNetworkError("Incomplete media stream")
        receipt = _object(response.get("singleFile"))
        if not receipt or receipt.get("size", stat.st_size) != stat.st_size:
            raise PermanentAssetError("Invalid original size in upload receipt")
        local = datetime.now().astimezone()
        offset = local.utcoffset()
        metadata = {
            "fileName": path.name, "lastModDate": stat.st_mtime_ns // 1_000_000,
            "timeZoneOffset": -int(offset.total_seconds() / 60) if offset else 0,
            "singleFileUploadRequest": receipt,
        }
        return _registration(self._post(base + "putAsset", params=self._params, json={
            "zoneName": zone, "files": [metadata], "importGroup": group,
            "localTimeZoneId": local.tzname() or "UTC",
        }))

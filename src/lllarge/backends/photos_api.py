"""Private Photos transport. One streamed write per registration, no automatic POST replay."""

from __future__ import annotations

import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

import requests

from lllarge.backends.base import RequestOutcome, UploadReceipt
from lllarge.backends.confirmations import unconfirmed
from lllarge.backends.photos_catalog import PhotosCatalog
from lllarge.backends.photos_http import (
    CLOUD_STATUS,
    check_cloud_error,
    check_status,
    parse_retry_after,
    trusted_url,
)
from lllarge.backends.request_pacer import THROTTLED, RequestPacer
from lllarge.backends.smart_switch import UploadMetadata
from lllarge.backends.upload_stream import open_upload
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RequestDeferred,
    TransientNetworkError,
)
from lllarge.i18n import tr

_ZONE = {"zoneName": "PrimarySync", "zoneType": "REGULAR_CUSTOM_ZONE"}
_DATABASE = "/database/1/com.apple.photos.cloud/production/private"


def _describe_503(response: requests.Response, outcome: RequestOutcome) -> None:
    # requests already buffered this small error response. Never forward its contents
    # or the free-form Content-Type, which can carry arbitrary server data.
    body = getattr(response, "content", None)
    if not isinstance(body, bytes):
        return
    outcome.response_bytes = len(body)
    mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if not body:
        outcome.response_kind = "empty"
    elif mime in ("text/html", "application/xhtml+xml"):
        outcome.response_kind = "html"
    elif mime == "application/json" or mime.endswith("+json"):
        outcome.response_kind = "json"
    elif mime.startswith("text/"):
        outcome.response_kind = "text"
    else:
        outcome.response_kind = "other"


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise TransientNetworkError("Unexpected iCloud response")
    check_cloud_error(value)
    return value


def _receipt(item: dict) -> UploadReceipt | None:
    master, asset = item.get("cplMaster"), item.get("cplAsset")
    for name in (master, asset):
        if (
            not isinstance(name, str)
            or not 0 < len(name) <= 256
            or not name.isprintable()
            or any(c.isspace() for c in name)
        ):
            return None
    if master == asset:
        return None
    return UploadReceipt(master, asset)


def _hint_kind(body: Any) -> str:
    """Describe why a 503 can or cannot support an exact lookup. No provider text."""
    if isinstance(body, dict):
        return "object"
    if not isinstance(body, list) or len(body) != 1 or not isinstance(body[0], dict):
        return "unexpected"
    item = body[0]
    if "cplMaster" not in item and "cplAsset" not in item:
        return "missing"
    if "cplMaster" not in item or "cplAsset" not in item:
        return "partial"
    return "pair" if _receipt(item) else "invalid"


def _registration(result: Any, *, http_status: int = 200, delay: float = 0.0) -> UploadReceipt:
    if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
        check_status(http_status, delay or None)
        raise unconfirmed()
    item = result[0]
    receipt = _receipt(item)
    reply = item.get("response", {})
    if isinstance(reply, dict):
        delay = max(delay, parse_retry_after(str(reply.get("retryAfter", ""))) or 0.0)
    try:
        check_status(http_status, delay or None)
        check_cloud_error(item)
        if not isinstance(reply, dict):
            raise unconfirmed()
        check_cloud_error(reply)
        status = reply.get("status", 200)
        if type(status) is not int:
            raise unconfirmed()
        if status != 409:  # Existing copies also require the same independent verification.
            check_status(status, delay or None)
    except TransientNetworkError as exc:
        if receipt and exc.http_status in THROTTLED:
            # This pair only narrows the recovery search. It is not a successful write.
            exc.receipt_hint = receipt
        raise
    if not receipt:
        raise unconfirmed()
    return receipt


def _read_error_fields(record: dict, outcome: RequestOutcome) -> None:
    # Never forward arbitrary strings, messages, receipts or identifiers.
    code = record.get("serverErrorCode")
    if isinstance(code, str) and code in CLOUD_STATUS:
        outcome.server_code = code
    status = record.get("status")
    if type(status) is int and 100 <= status <= 599:
        outcome.response_status = status
    after = parse_retry_after(str(record.get("retryAfter", "")))
    if after is not None:
        outcome.body_after = max(outcome.body_after or 0, after)


def _record_throttles(body: dict, outcome: RequestOutcome, delay: float) -> None:
    # A successful HTTP envelope can contain both valid and throttled records.
    # Preserve per-record decisions in the caller while gating other workers now.
    for key in ("records", "batch", "zones"):
        records = body.get(key)
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("serverErrorCode"), str):
                continue
            try:
                check_cloud_error(record)
            except TransientNetworkError as exc:
                if exc.http_status in THROTTLED:
                    _read_error_fields(record, outcome)
                    if delay > (exc.retry_after or 0):
                        record["retryAfter"] = delay
                    outcome.status = exc.http_status
                    outcome.retry_after = max(outcome.retry_after, exc.retry_after or 0, delay)
            except (AuthExpiredError, PermanentAssetError):
                pass  # The caller handles these for the affected records only.


REGISTRATION_TTL = 300
MAX_SAVED_REGISTRATIONS = 32


class PhotosAPI(PhotosCatalog):
    def __init__(
        self,
        *,
        session: requests.Session,
        webservices: dict,
        params: dict,
        pacer: RequestPacer | None = None,
    ) -> None:
        self.session = session
        self.pacer = pacer or RequestPacer()
        self._deferred: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
        self._lock = Lock()
        self._services = webservices
        self._params = {**params, "remapEnums": True, "getCurrentSyncToken": True}

    def _service(self, name: str) -> str:
        info = self._services.get(name)
        if not isinstance(info, dict) or not info.get("url"):
            raise AuthExpiredError(
                "Missing iCloud web service",
                http_status=403,
                user_message=tr("msg.check_web"),
            )
        return trusted_url(info["url"]).rstrip("/")

    def _post(self, url: str, *, stage: str, **kwargs: Any) -> Any:
        url = trusted_url(url)
        with (
            self.pacer.request(stage) as outcome,
            self.session.post(
                url,
                timeout=(15, 120),
                allow_redirects=False,
                **kwargs,
            ) as response,
        ):
            outcome.http_status = response.status_code
            if response.status_code == 503 and stage in ("reserve", "register"):
                _describe_503(response, outcome)
            outcome.header_after = parse_retry_after(response.headers.get("Retry-After"))
            delay = outcome.header_after or 0.0
            try:
                body = response.json()
            except ValueError:
                if stage == "register" and response.status_code == 503:
                    outcome.registration_hint = "non_json"
                check_status(response.status_code, delay or None)
                raise TransientNetworkError("Invalid iCloud response") from None
            record = body[0] if stage == "register" and isinstance(body, list) and body else body
            if isinstance(record, dict):
                _read_error_fields(record, outcome)
                if isinstance(record.get("response"), dict):
                    _read_error_fields(record["response"], outcome)
                delay = max(delay, outcome.body_after or 0.0)
            try:
                if stage == "register":
                    if isinstance(body, dict):
                        check_status(response.status_code, delay or None)
                        check_cloud_error(body)
                    result = _registration(body, http_status=response.status_code, delay=delay)
                    outcome.status = response.status_code
                    return result
                check_status(response.status_code, delay or None)
                value = _object(body)
            except TransientNetworkError as exc:
                if stage == "register" and exc.http_status == 503:
                    outcome.registration_hint = _hint_kind(body)
                if exc.http_status in THROTTLED and delay > (exc.retry_after or 0):
                    exc.retry_after = delay
                raise
            outcome.status = response.status_code
            if stage in ("catalog", "confirm"):
                _record_throttles(value, outcome, delay)
            return value

    def cloudkit(self, path: str, payload: dict, *, stage: str = "catalog") -> dict:
        url = self._service("ckdatabasews") + _DATABASE + path
        content_type = "application/json" if path == "/records/modify" else "text/plain"
        return self._post(
            url,
            stage=stage,
            params=self._params,
            json=payload,
            headers={"Content-Type": content_type},
        )

    def lookup(self, *, record_names: list[str]) -> list[dict]:
        response = self.cloudkit(
            "/records/lookup",
            {
                "records": [{"recordName": name} for name in record_names],
                "zoneID": _ZONE,
                "desiredKeys": ["masterRef", "resOriginalRes", "isDeleted"],
            },
            stage="confirm",
        )
        records = response.get("records")
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise TransientNetworkError("Invalid iCloud lookup")
        return records

    def upload_file(self, path: Path, *, metadata: UploadMetadata | None = None) -> UploadReceipt:
        self._service("ckdatabasews")  # Require both endpoints before writing any bytes.
        base = self._service("photosupload") + "/photosupload/"
        group = str(uuid4())
        stat = path.stat()
        size = metadata.size(stat.st_size) if metadata else stat.st_size
        filename = metadata.name(path) if metadata else path.name
        capture = metadata.capture_time() if metadata else None
        # Only a locally blocked putAsset can resume this way. Pop before any
        # network I/O so a lost write response can never result in a replay.
        key = (
            str(path),
            getattr(stat, "st_dev", None),
            getattr(stat, "st_ino", None),
            stat.st_mtime_ns,
            stat.st_size,
            metadata.registration_key() if metadata else None,
        )
        with self._lock:
            now = time.monotonic()
            expired = [
                k for k, (when, _) in self._deferred.items() if now - when >= REGISTRATION_TTL
            ]
            for k in expired:
                del self._deferred[k]
            saved = self._deferred.pop(key, None)
        for _ in expired:
            self.pacer.registration_event("expired")
        if saved:
            result = self._register(base, key, saved[1], saved[0])
            self.pacer.registration_event("restored")
            return UploadReceipt(result.master_id, result.asset_id, reused_upload=True)
        zone = _ZONE["zoneName"]
        reserved = self._post(
            base + "createUploadUrl",
            stage="reserve",
            params=self._params,
            json={"zoneName": zone, "assets": {group: size}},
        )
        url = trusted_url(_object(reserved.get("uploadUrls")).get(group))
        with open_upload(path, stat, metadata) as source:
            response = self._post(url, stage="upload", data=source)
            if source.tell() != size:
                raise TransientNetworkError("Incomplete media stream")
        receipt = _object(response.get("singleFile"))
        if not receipt or receipt.get("size", size) != size:
            raise PermanentAssetError("Invalid original size in upload receipt")
        # lastModDate is a registration hint. Only assetDate in a fresh catalog
        # can confirm which capture time Photos ultimately used.
        modified = stat.st_mtime_ns // 1_000_000
        local = datetime.now().astimezone() if metadata is None else datetime.now(UTC)
        if capture is not None:
            local = capture
            modified = (capture - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1)
        offset = local.utcoffset()
        file_fields = {
            "fileName": filename,
            "lastModDate": modified,
            "timeZoneOffset": -int(offset.total_seconds() / 60) if offset else 0,
            "singleFileUploadRequest": receipt,
        }
        return self._register(
            base,
            key,
            {
                "zoneName": zone,
                "files": [file_fields],
                "importGroup": group,
                "localTimeZoneId": local.tzname() or "UTC",
            },
        )

    def _register(
        self,
        base: str,
        key: tuple,
        payload: dict,
        received: float | None = None,
    ) -> UploadReceipt:
        first_attempt = received is None
        if received is None:
            received = time.monotonic()
        try:
            return self._post(
                base + "putAsset",
                stage="register",
                params=self._params,
                json=payload,
            )
        except Exception as exc:
            if isinstance(exc, RequestDeferred):
                # Never persist the receipt, signed URLs or keys to disk.
                with self._lock:
                    self._deferred[key] = received, payload
                    evicted = len(self._deferred) > MAX_SAVED_REGISTRATIONS
                    if evicted:
                        self._deferred.popitem(last=False)
                exc.registration_saved = True
                if first_attempt:
                    self.pacer.registration_event("saved")
                if evicted:
                    self.pacer.registration_event("evicted")
            else:
                exc.registration_started = True
            receipt = payload["files"][0]["singleFileUploadRequest"]
            checksum = receipt.get("fileChecksum")
            if isinstance(checksum, str) and 0 < len(checksum) <= 256:
                exc.original_checksum = checksum
            raise

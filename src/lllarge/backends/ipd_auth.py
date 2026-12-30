"""iCloud account access and isolated, optional session persistence."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import requests
from pyicloud_ipd import PyiCloudService
from pyicloud_ipd.base import HEADER_DATA
from pyicloud_ipd.exceptions import PyiCloudException
from pyicloud_ipd.sms import _SMSParser

from lllarge.backends.photos_http import check_status, parse_retry_after, trusted_url
from lllarge.errors import AuthExpiredError, TransientNetworkError
from lllarge.i18n import tr

_LOGIN = "https://idmsa.apple.com/appleauth/auth"
_SETUP = "https://setup.icloud.com/setup/ws/1/"
_SESSION_FIELDS = {"client_id", "account_country", "session_token", "trust_token"}


def _denied(message: str | None = None) -> AuthExpiredError:
    message = message or tr("msg.sign_in_denied")
    return AuthExpiredError(message, user_message=message, http_status=401)


def _json(response: requests.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


class ChallengeExpiredError(AuthExpiredError):
    """This challenge cannot accept another code. A new request is required."""


class IpdSession(requests.Session):
    """Keep tokens and scoped cookies together, separate from older clients."""

    def __init__(self, account: str, cookie_directory: str):
        super().__init__()
        name = hashlib.sha256(account.strip().casefold().encode()).hexdigest()
        self.session_path = Path(cookie_directory) / "ipd-v1" / f"{name}.json"
        self.data: dict[str, Any] = {}
        self.challenge_pending = False
        self._load()

    def _load(self) -> None:
        try:
            saved = json.loads(self.session_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or not isinstance(saved.get("data"), dict):
                return
            for entry in saved["cookies"]:
                cookie = requests.cookies.create_cookie(**entry)
                if cookie.domain and not cookie.is_expired():
                    self.cookies.set_cookie(cookie)
            self.data.update(
                {
                    key: value
                    for key, value in saved["data"].items()
                    if key in _SESSION_FIELDS and isinstance(value, str)
                }
            )
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.cookies.clear()

    def save(self) -> None:
        directory = self.session_path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        cookies = [
            dict(
                name=c.name,
                value=c.value,
                domain=c.domain,
                path=c.path,
                secure=c.secure,
                expires=c.expires,
                discard=c.discard,
            )
            for c in self.cookies
            if c.domain and not c.is_expired()
        ]
        data = {key: value for key, value in self.data.items() if key in _SESSION_FIELDS}
        fd, name = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"data": data, "cookies": cookies}, handle)
            os.replace(name, self.session_path)
        finally:
            Path(name).unlink(missing_ok=True)

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        # A redirect must never replay a registration, media body or verification code.
        auth = url.startswith((_LOGIN, _SETUP))
        if auth or method.upper() not in ("GET", "HEAD"):
            kwargs["allow_redirects"] = False
        kwargs.setdefault("timeout", 30)
        try:
            response = super().request(method, url, **kwargs)
        except requests.RequestException:
            if auth:
                raise TransientNetworkError(tr("msg.apple_unreachable")) from None
            raise
        if not auth:
            return response
        status = response.status_code
        if status in (408, 421, 429) or status >= 500:
            check_status(status, parse_retry_after(response.headers.get("Retry-After")))
        if 300 <= status < 400:
            raise _denied()
        for header, field in HEADER_DATA.items():
            if value := response.headers.get(header):
                self.data[field] = value
        if url == _LOGIN + "/signin/complete":
            self.challenge_pending = status == 409
        if url.startswith(_SETUP) or url.endswith("/2sv/trust"):
            if not response.ok:
                raise _denied()
        return response

    def clear_persistence(self) -> None:
        self.data.clear()
        self.cookies.clear()
        self.session_path.unlink(missing_ok=True)
        with suppress(OSError):
            self.session_path.parent.rmdir()  # only when empty


class _AccountClient(PyiCloudService):
    def authenticate(self, force_refresh: bool = False) -> None:
        # The SDK normally signs in from __init__, before we can replace its
        # diagnostic HTTP session. The adapter starts authentication explicitly.
        pass


class IpdService:
    """Use icloudpd's sign-in protocol without CLI, keychain or request logging."""

    def __init__(
        self,
        account: str,
        password: str | None = None,
        *,
        cookie_directory: str,
        authenticate: bool = True,
        pause_2fa: bool = False,
    ):
        self.session = IpdSession(account, cookie_directory)
        # The SDK constructor reads its own legacy per-account cookie files.
        # Bootstrap in an empty directory and never give it a password provider.
        Path(cookie_directory).mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cookie_directory) as empty:
            client = _AccountClient(
                "com",
                "unused",
                lambda: None,
                cookie_directory=empty,
                client_id=self.session.data.get("client_id") or f"auth-{uuid4()}",
            )
        # Keep the account out of SDK-generated paths and diagnostic messages.
        client.apple_id = account
        self.session.headers.update(client.session.headers)
        client.session.close()
        client.session = self.session
        client.session_data = self.session.data
        client.session_data["client_id"] = client.client_id
        self._client = client
        self.params = client.params
        self.webservices: dict[str, Any] = {}
        self.two_factor_delivery_method = "unknown"
        self._phone_id: int | None = None
        self._photos: Any = None
        self._photos_lock = Lock()
        self._pcs_until = 0.0
        self._quota_until = 0.0
        if authenticate:
            self.authenticate(password=password, pause_2fa=pause_2fa)

    @property
    def is_trusted_session(self) -> bool:
        return self._client.data.get("hsaTrustedBrowser") is True

    @property
    def requires_2fa(self) -> bool:
        # HSA2 accounts with only SMS can lack hasICloudQualifyingDevice.
        if self.session.challenge_pending:
            return True
        data = self._client.data
        return bool(data.get("hsaChallengeRequired")) or (
            data.get("dsInfo", {}).get("hsaVersion") == 2 and not self.is_trusted_session
        )

    def authenticate(self, *, password: str | None = None, pause_2fa: bool = True) -> None:
        try:
            if pause_2fa:
                if not self.session.data.get("session_token"):
                    return
                self._client.data = self._client._validate_token()
            elif password:
                # Never reuse an earlier session token after a failed sign-in.
                self.session.data.pop("session_token", None)
                self._client._authenticate_srp(password)
                if self.session.challenge_pending:
                    # A 409 can provide only a challenge, without a usable token
                    # for accountLogin until after the user approves the prompt.
                    return
                if not self.session.data.get("session_token"):
                    raise _denied()
                self._client._authenticate_with_token()
            else:
                raise _denied()
        except (PyiCloudException, ValueError, KeyError, TypeError, AttributeError):
            raise _denied(tr("msg.check_credentials")) from None
        self._refresh_account()

    def _refresh_account(self) -> None:
        data = self._client.data
        if not isinstance(data, dict) or not isinstance(data.get("dsInfo"), dict):
            raise _denied()
        self.webservices = data.get("webservices") or {}
        if self.requires_2fa:
            return
        if not self.is_trusted_session or not data["dsInfo"].get("dsid"):
            raise _denied()
        self.params["dsid"] = data["dsInfo"]["dsid"]
        self.session.save()

    def _options(self, *, as_json: bool = False) -> dict[str, Any]:
        response = self.session.get(
            _LOGIN,
            headers=self._client._get_auth_headers(
                {"Accept": "application/json" if as_json else "text/html"}
            ),
        )
        if response.status_code not in (200, 409):
            raise _denied()
        data = _json(response)
        if not data and not as_json:
            parser = _SMSParser()
            with suppress(ValueError):
                parser.feed(response.text)
                parser.close()
                data = dict(parser.sms_data)
        return data.get("direct", {}).get("twoSV", data)

    @staticmethod
    def _sms_number(options: dict[str, Any]) -> int | None:
        for parent in (options, options.get("bridgeInitiateData") or {}):
            for block in (parent, parent.get("phoneNumberVerification") or {}):
                phones = block.get("trustedPhoneNumbers") or []
                selected = block.get("trustedPhoneNumber")
                if selected:
                    phones = [selected, *phones]
                for phone in phones:
                    if isinstance(phone.get("id"), int) and phone.get("pushMode") in (None, "sms"):
                        return phone["id"]
        return None

    def request_2fa_code(self) -> bool:
        if not self.requires_2fa:
            return False
        if self.two_factor_delivery_method in ("trusted_device", "sms"):
            return True
        options = self._options()
        if options.get("keyNames") or options.get("fsaChallenge"):
            self.two_factor_delivery_method = "security_key"
            return False
        headers = self._client._get_auth_headers({"Accept": "application/json"})
        if options.get("hasTrustedDevices") or (
            options.get("bridgeInitiateData") and options.get("hasTrustedDevices") is not False
        ):
            response = self.session.put(
                f"{_LOGIN}/verify/trusteddevice/securitycode", headers=headers
            )
            if response.ok and not _json(response).get("hasError"):
                self.two_factor_delivery_method = "trusted_device"
                return True
        number = self._sms_number(options)
        if number is None:
            # The HTML prompt can omit the trusted number. Only ask for JSON
            # when necessary, and never retry a push after a transport failure.
            fallback = self._options(as_json=True)
            if fallback.get("keyNames") or fallback.get("fsaChallenge"):
                self.two_factor_delivery_method = "security_key"
                return False
            number = self._sms_number(fallback)
        if number is None:
            return False
        response = self.session.put(
            f"{_LOGIN}/verify/phone",
            headers=self._client._get_auth_headers(),
            json={"phoneNumber": {"id": number}, "mode": "sms"},
        )
        if not response.ok or _json(response).get("hasError"):
            return False
        self._phone_id = number
        self.two_factor_delivery_method = "sms"
        return True

    def use_existing_trusted_device_code(self) -> None:
        """Invalidate the previous route before an explicit resend."""
        self.two_factor_delivery_method = "unknown"
        self._phone_id = None

    def validate_2fa_code(self, code: str) -> bool:
        if self.two_factor_delivery_method not in ("trusted_device", "sms"):
            raise ChallengeExpiredError(tr("msg.request_code"))
        data: dict[str, Any] = {"securityCode": {"code": code}}
        route = "trusteddevice"
        if self._phone_id is not None:
            route = "phone"
            data.update(phoneNumber={"id": self._phone_id}, mode="sms")
        response = self.session.post(
            f"{_LOGIN}/verify/{route}/securitycode",
            json=data,
            headers=self._client._get_auth_headers({"Accept": "application/json"}),
        )
        body = _json(response)
        security = body.get("securityCode") or {}
        if (
            response.status_code in (404, 410)
            or security.get("securityCodeLocked")
            or security.get("tooManyCodesValidated")
        ):
            self.use_existing_trusted_device_code()
            raise ChallengeExpiredError(tr("msg.request_code"))
        if (
            response.status_code not in (200, 204, 409, 412)
            or body.get("hasError")
            or body.get("serviceErrors")
        ):
            return False
        if not self._client._sms_code_is_valid(response):
            return False
        self.use_existing_trusted_device_code()
        return self.trust_session()

    def trust_session(self) -> bool:
        try:
            if not self._client.trust_session():
                raise _denied()
        except (PyiCloudException, ValueError, KeyError, TypeError):
            raise _denied() from None
        self.session.challenge_pending = False
        self._refresh_account()
        return self.is_trusted_session and not self.requires_2fa

    def logout(self) -> None:
        try:
            if self.params.get("dsid"):
                self.session.post(
                    _SETUP + "logout",
                    params=self.params,
                    data=json.dumps({"trustBrowser": False, "allBrowsers": False}),
                    headers={"Content-Type": "text/plain;charset=UTF-8"},
                )
        finally:
            self.session.clear_persistence()
            self.session.close()
            self._client.data.clear()

    @property
    def account(self) -> SimpleNamespace:
        if not self.is_trusted_session or self.requires_2fa:
            raise _denied()
        if time.monotonic() >= self._quota_until:
            root = self.webservices["account"]["url"].rstrip("/")
            response = self.session.post(
                trusted_url(root + "/setup/ws/1/storageUsageInfo"), params=self.params
            )
            check_status(
                response.status_code, parse_retry_after(response.headers.get("Retry-After"))
            )
            data = _json(response)
            info = data["storageUsageInfo"]
            used, total = info["usedStorageInBytes"], info["totalStorageInBytes"]
            if not all(type(n) is int and n >= 0 for n in (used, total)):
                raise ValueError("Invalid iCloud storage usage")
            quota = data.get("quotaStatus") or {}
            usage = SimpleNamespace(
                used_storage_in_bytes=used,
                total_storage_in_bytes=total,
                available_storage_in_bytes=max(0, total - used),
                quota_over=quota.get("overQuota", used >= total),
                quota_almost_full=quota.get("almost-full", False),
            )
            self._account = SimpleNamespace(storage=SimpleNamespace(usage=usage))
            self._quota_until = time.monotonic() + 60
        return self._account

    def _check_pcs(self) -> None:
        """Only protected accounts need an approval and a successful PCS grant."""
        workflow = {"workflowUuid": str(uuid4()).upper()}

        def call(name: str, **extra: Any) -> dict[str, Any]:
            return _json(
                self.session.post(
                    _SETUP + name,
                    params=self.params,
                    data=json.dumps({**workflow, **extra}),
                    headers={"Content-Type": "text/plain;charset=UTF-8"},
                )
            )

        state = call("requestWebAccessState")
        if (
            not state
            or state.get("isWebAccessAllowed") is False
            or state.get("error")
            or state.get("hasError")
        ):
            raise _denied(tr("msg.allow_web"))
        if not state.get("isICDRSDisabled") and state.get("isDeviceConsentedForPCS") is not False:
            return
        if not state.get("isDeviceConsentedForPCS"):
            call("enableDeviceConsentForPCS")
            for _ in range(20):
                time.sleep(3)
                if call("requestWebAccessState").get("isDeviceConsentedForPCS"):
                    break
            else:
                raise _denied(tr("msg.approve_web"))
        self.session.get(_SETUP + "generateSessionIdToken", params=self.params)
        for attempt in range(11):
            if attempt:
                time.sleep(3)
            result = call(
                "requestPCS",
                appName="photos",
                isFinalAttempt=attempt == 10,
                derivedFromUserAction=attempt == 0,
            )
            if result.get("status") == "success":
                return
        raise _denied(tr("msg.photos_access_denied"))

    @property
    def photos(self) -> Any:
        from lllarge.backends.photos_api import PhotosAPI

        with self._photos_lock:
            if not self.is_trusted_session or self.requires_2fa:
                raise _denied()
            if time.monotonic() >= self._pcs_until:
                self._check_pcs()
                self._pcs_until = time.monotonic() + 6 * 3600
            if self._photos is None:
                self._photos = PhotosAPI(
                    session=self.session, webservices=self.webservices, params=self.params
                )
            return self._photos

"""Synthetic credentials, offline HTTP responses and temporary session directories."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests

from lllarge.backends import ipd_auth
from lllarge.backends.ipd_auth import ChallengeExpiredError, IpdService, IpdSession
from lllarge.errors import (
    AuthExpiredError,
    PermanentAssetError,
    RateLimitError,
    ServiceUnavailableError,
)

USER = "synthetic@example.invalid"
PENDING = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": True}
SIGNED_IN = {
    "dsInfo": {"hsaVersion": 2, "dsid": "test"},
    "hsaTrustedBrowser": True,
    "webservices": {
        "account": {"url": "https://account.icloud.com"},
        "ckdatabasews": {"url": "https://test.icloud.com"},
    },
}


@pytest.fixture
def api(monkeypatch, tmp_path):
    """Intercept the HTTP adapter below requests. No credentials or domains are resolved."""
    calls = []
    routes = {}

    def send(adapter, request, **kwargs):
        assert kwargs["timeout"]
        endpoint = urlsplit(request.url).path.split("/")[-1]
        calls.append(request)
        assert endpoint in routes, endpoint
        route = routes[endpoint]
        status, body, headers = route.pop(0) if isinstance(route, list) else route
        response = requests.Response()
        response.status_code = status
        response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
        response.headers.update(headers)
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", lambda *a, **k: None)
    monkeypatch.setattr(requests.sessions, "get_environ_proxies", lambda *a, **k: {})

    def service(**kwargs):
        return IpdService(USER, cookie_directory=str(tmp_path), **kwargs)

    return SimpleNamespace(service=service, calls=calls, routes=routes)


@pytest.mark.parametrize("sms", [False, True])
def test_login_trust_restore_logout_and_quota(api, monkeypatch, tmp_path, sms):
    old = tmp_path / "synthetic.session"
    old.write_bytes(b"untouched")
    options = {"hasTrustedDevices": not sms}
    if sms:
        options["phoneNumberVerification"] = {"trustedPhoneNumbers": [{"id": 8}]}
    boot = json.dumps({"direct": {"twoSV": options}})
    api.routes.update(
        complete=(200, {}, {"X-Apple-Session-Token": "token", "scnt": "challenge"})
        if sms
        else (409, {}, {"scnt": "challenge"}),
        accountLogin=([(200, PENDING, {})] if sms else []) + [(200, SIGNED_IN, {})],
        auth=(200, f'<script type="application/json" class="boot_args">{boot}</script>', {}),
        phone=(200, {}, {}),
        securitycode=(204, "", {}),
        trust=(204, "", {"X-Apple-TwoSV-Trust-Token": "trust", "X-Apple-Session-Token": "token"}),
        validate=(200, SIGNED_IN, {}),
        logout=(200, {"success": True}, {}),
        storageUsageInfo=(
            200,
            {
                "storageUsageInfo": {
                    "usedStorageInBytes": 12,
                    "totalStorageInBytes": 100,
                },
                "quotaStatus": {"almost-full": True},
            },
            {},
        ),
    )

    def sign_in(client, password):
        assert password == "synthetic-password"
        client.session.post(client.AUTH_ENDPOINT + "/signin/complete")

    monkeypatch.setattr(ipd_auth._AccountClient, "_authenticate_srp", sign_in)
    service = api.service(password="synthetic-password")
    assert len(api.calls) == (2 if sms else 1)
    assert service.requires_2fa and not service.is_trusted_session
    assert not service.session.session_path.exists()
    assert service.request_2fa_code()
    assert service.two_factor_delivery_method == ("sms" if sms else "trusted_device")
    assert api.calls[-1].method == "PUT"
    assert api.calls[-1].headers["scnt"] == "challenge"
    api.routes["securitycode"] = [
        (409, {"securityCode": {"valid": False}}, {}),
        (409, {"securityCode": {"valid": True}}, {}),
    ]
    assert not service.validate_2fa_code("323232")
    assert service.validate_2fa_code("424242")
    request = api.calls[-3]
    route = "phone" if sms else "trusteddevice"
    assert request.method == "POST" and request.url.endswith(f"/verify/{route}/securitycode")
    if sms:
        assert json.loads(request.body)["phoneNumber"] == {"id": 8}
    assert service.is_trusted_session and not service.requires_2fa
    assert service.webservices == SIGNED_IN["webservices"]
    assert service.params["dsid"] == "test"
    path = service.session.session_path
    assert path.parent.name == "ipd-v1" and USER not in str(path)
    saved = path.read_text(encoding="utf-8")
    assert all(value not in saved for value in ("synthetic-password", "424242", "challenge"))
    assert service._client.password_provider() is None
    api.calls.clear()
    restored = api.service(authenticate=False, pause_2fa=True)
    assert not api.calls
    restored.authenticate(pause_2fa=True)
    assert len(api.calls) == 1 and api.calls[0].url.endswith("/validate")
    assert restored.is_trusted_session and restored.params == service.params
    usage = restored.account.storage.usage
    assert usage.total_storage_in_bytes == 100 and usage.available_storage_in_bytes == 88
    assert usage.quota_almost_full
    assert restored.account.storage.usage is usage and len(api.calls) == 2
    restored.logout()
    assert json.loads(api.calls[-1].body) == {"allBrowsers": False, "trustBrowser": False}
    assert not path.exists()
    assert old.read_bytes() == b"untouched"


def test_srp_failure_does_not_repeat_or_reveal_credentials(api, tmp_path, caplog):
    api.routes["init"] = (503, "private", {"Retry-After": "123"})
    with pytest.raises(ServiceUnavailableError) as failed:
        api.service(password="synthetic-password")
    assert len(api.calls) == 1
    assert failed.value.retry_after == 123 and "private" not in str(failed.value)
    assert USER not in caplog.text and "synthetic-password" not in caplog.text
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("status", [200, 401])
def test_passive_lookup_never_triggers_challenge(api, status):
    service = api.service(authenticate=False)
    service.authenticate(pause_2fa=True)
    assert not api.calls
    service.session.data["session_token"] = "synthetic"
    api.routes["validate"] = (status, PENDING, {})
    if status == 401:
        with pytest.raises(AuthExpiredError):
            service.authenticate(pause_2fa=True)
    else:
        service.authenticate(pause_2fa=True)
    assert not service.is_trusted_session and len(api.calls) == 1
    assert not service.session.session_path.exists()


def test_challenge_errors_and_throttle_do_not_send_fallback(api):
    service = api.service(authenticate=False)
    service._client.data = PENDING.copy()
    api.routes["auth"] = (
        200,
        {
            "hasTrustedDevices": True,
            "trustedPhoneNumber": {"id": 3},
        },
        {},
    )
    api.routes["securitycode"] = [
        (429, "private", {"Retry-After": "65"}),
        (503, "private", {"Retry-After": "70"}),
        (204, "", {}),
        (410, "private", {}),
    ]
    with pytest.raises(RateLimitError) as limited:
        service.request_2fa_code()
    assert limited.value.retry_after == 65 and "private" not in str(limited.value)
    with pytest.raises(ServiceUnavailableError) as failed:
        service.request_2fa_code()
    assert failed.value.retry_after == 70
    assert service.request_2fa_code()
    with pytest.raises(ChallengeExpiredError):
        service.validate_2fa_code("123456")
    with pytest.raises(ChallengeExpiredError):
        service.validate_2fa_code("123456")
    assert len(api.calls) == 7


def test_missing_phone_in_html_falls_back_to_json_once(api):
    service = api.service(authenticate=False)
    service._client.data = PENDING.copy()
    api.routes.update(
        auth=[
            (200, {"hasTrustedDevices": True}, {}),
            (200, {"trustedPhoneNumber": {"id": 13, "pushMode": "sms"}}, {}),
        ],
        securitycode=(400, {"hasError": True}, {}),
        phone=(200, {}, {}),
    )
    assert service.request_2fa_code()
    assert service.request_2fa_code()
    assert service.two_factor_delivery_method == "sms"
    assert [r.method for r in api.calls] == ["GET", "PUT", "GET", "PUT"]
    assert api.calls[2].headers["Accept"] == "application/json"
    assert json.loads(api.calls[3].body)["phoneNumber"] == {"id": 13}


def test_cookie_scope_and_no_persistence_during_upload(api, tmp_path):
    session = IpdSession(USER, str(tmp_path))
    session.cookies.set("test", "value", domain=".icloud.com", path="/scope", secure=True)
    session.data.update(password="never", session_token="token")
    session.save()
    assert "never" not in session.session_path.read_text(encoding="utf-8")
    restored = IpdSession(USER, str(tmp_path))
    assert restored.cookies.get("test", domain=".icloud.com", path="/scope") == "value"
    assert next(iter(restored.cookies)).secure
    api.routes["upload"] = (307, "", {"Location": "https://other.invalid/unsafe"})
    restored.save = Mock(side_effect=AssertionError)
    assert restored.post("https://test.icloud.com/upload", data=b"data").status_code == 307
    assert len(api.calls) == 1 and "Cookie" not in api.calls[0].headers
    restored.save.assert_not_called()


def test_lazy_photos_waits_for_pcs_and_keeps_single_client(api, monkeypatch):
    factory = Mock()
    monkeypatch.setitem(
        sys.modules, "lllarge.backends.photos_api", SimpleNamespace(PhotosAPI=factory)
    )
    monkeypatch.setattr(ipd_auth.time, "sleep", lambda _: None)
    service = api.service(authenticate=False)
    service._client.data = SIGNED_IN.copy()
    service._refresh_account()
    assert not api.calls
    api.routes.update(
        requestWebAccessState=[
            (200, {"isWebAccessAllowed": False}, {}),
            (200, {"isICDRSDisabled": True, "isDeviceConsentedForPCS": False}, {}),
            (200, {"isDeviceConsentedForPCS": True}, {}),
        ],
        enableDeviceConsentForPCS=(200, {}, {}),
        generateSessionIdToken=(200, {}, {}),
        requestPCS=[(200, {"status": "pending"}, {}), (200, {"status": "success"}, {})],
    )
    with pytest.raises(AuthExpiredError):
        _ = service.photos
    factory.assert_not_called()
    assert service.photos is service.photos
    factory.assert_called_once_with(
        session=service.session, webservices=service.webservices, params=service.params
    )
    assert len(api.calls) == 7
    assert json.loads(api.calls[-2].body)["derivedFromUserAction"] is True
    assert json.loads(api.calls[-1].body)["derivedFromUserAction"] is False


def test_quota_rejects_non_apple_origin(api):
    service = api.service(authenticate=False)
    service._client.data = SIGNED_IN.copy()
    service.webservices = {"account": {"url": "https://example.invalid"}}
    with pytest.raises(PermanentAssetError):
        _ = service.account
    assert not api.calls

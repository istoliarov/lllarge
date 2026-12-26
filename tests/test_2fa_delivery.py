"""Offline tests using pyicloud's own routing logic with synthetic Apple responses."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudTrustedDeviceChallengeRequiredException,
    PyiCloudTrustedDevicePromptException,
)

from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.errors import AuthExpiredError, RateLimitError

ACCOUNT = "synthetic@example.invalid"
DEVICE = {
    "authInitialRoute": "auth/bridge/step",
    "hasTrustedDevices": True,
    "bridgeInitiateData": {"synthetic": True},
}
SMS = {"mode": "sms", "trustedPhoneNumber": {"id": 1, "pushMode": "sms"}}


def simulated_login(tmp_path, options):
    # Keep pyicloud's normal automatic dispatch and in-flight deduplication. No SRP,
    # network calls, keychain, production cookies or actual devices are involved.
    service = PyiCloudService(ACCOUNT, authenticate=False, cookie_directory=str(tmp_path))
    service._trusted_device_bridge = Mock()
    service._get_mfa_auth_options = Mock(return_value=options)
    service.session.post = Mock(side_effect=PyiCloud2FARequiredException(ACCOUNT, Mock()))
    service.session.put = Mock()

    def factory(account, password, **kwargs):
        assert kwargs["pause_2fa"] is False
        service._srp_complete({}, pause_2fa=kwargs["pause_2fa"])
        return service

    return ICloudPhotosBackend(tmp_path, service_factory=factory), service


@pytest.mark.parametrize("route", ["trusted_device", "sms", "fallback"])
async def test_single_request_on_login_and_one_real_replacement(tmp_path, route):
    options = {"trusted_device": DEVICE, "sms": SMS, "fallback": DEVICE | SMS}
    backend, service = simulated_login(tmp_path, options[route])
    bridge = service._trusted_device_bridge
    if route == "fallback":
        bridge.start.side_effect = PyiCloudTrustedDevicePromptException("synthetic")
    send = bridge.start if route == "trusted_device" else service.session.put
    state = await backend.login(ACCOUNT, "synthetic")
    assert state.requires_2fa and not state.authenticated
    assert state.two_factor_delivery == ("trusted_device" if route == "trusted_device" else "sms")
    assert 0 < state.two_factor_retry_after <= 30
    await backend.get_auth_state()
    with pytest.raises(AuthExpiredError) as blocked:
        await backend.resend_2fa_code()
    assert blocked.value.http_status == 429
    assert send.call_count == 1

    backend._next_request = 0
    first, second = await asyncio.gather(
        backend.resend_2fa_code(), backend.resend_2fa_code(), return_exceptions=True
    )
    assert first.two_factor_delivery == state.two_factor_delivery and not first.authenticated
    assert isinstance(second, AuthExpiredError) and second.http_status == 429
    assert send.call_count == 2
    if route == "trusted_device":
        bridge.close.assert_called_once()


@pytest.mark.parametrize("options", [{}, {"keyNames": ["synthetic"]}])
async def test_no_code_form_if_delivery_is_unavailable(tmp_path, options):
    backend, _ = simulated_login(tmp_path, options)
    with pytest.raises(AuthExpiredError) as failure:
        await backend.login(ACCOUNT, "synthetic")
    assert ("ключ" if options else "способ") in failure.value.user_message
    state = await backend.get_auth_state()
    assert not state.requires_2fa and not state.authenticated


async def test_restored_untrusted_session_cannot_prompt_or_verify(tmp_path):
    service = SimpleNamespace(
        session=SimpleNamespace(data={"session_token": "synthetic"}),
        authenticate=Mock(),
        requires_2fa=True,
        is_trusted_session=False,
        request_2fa_code=Mock(),
    )
    backend = ICloudPhotosBackend(tmp_path, service_factory=Mock(return_value=service))
    backend._save_account_hint(ACCOUNT)
    state = await backend.get_auth_state()
    assert not state.authenticated and not state.requires_2fa
    assert state.two_factor_delivery is None
    with pytest.raises(AuthExpiredError):
        await backend.resend_2fa_code()
    with pytest.raises(AuthExpiredError):
        await backend.submit_2fa_code("123456")
    service.request_2fa_code.assert_not_called()


async def test_spent_challenge_or_failed_resend_never_reuses_verifier(tmp_path):
    backend, service = simulated_login(tmp_path, DEVICE)
    await backend.login(ACCOUNT, "synthetic")
    service.validate_2fa_code = Mock(
        side_effect=PyiCloudTrustedDeviceChallengeRequiredException("private")
    )
    with pytest.raises(AuthExpiredError, match="Запросите новый"):
        await backend.submit_2fa_code("123456")
    assert (await backend.get_auth_state()).two_factor_delivery is None
    backend._next_request = 0
    service._trusted_device_bridge.start.side_effect = PyiCloudAPIResponseException("private", 429)
    with pytest.raises(RateLimitError) as limit:
        await backend.resend_2fa_code()
    assert "private" not in limit.value.user_message
    with pytest.raises(AuthExpiredError) as inactive:
        await backend.submit_2fa_code("123456")
    assert inactive.value.http_status == 409
    service.validate_2fa_code.assert_called_once()

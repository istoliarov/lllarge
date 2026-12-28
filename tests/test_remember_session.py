"""Exercise the adapter's file persistence with a synthetic, network-free service."""

from pathlib import Path

import pytest

from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.ipd_auth import IpdSession
from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.errors import AuthExpiredError

ACCOUNT = "synthetic@example.invalid"


class FakeService:
    def __init__(
        self, account, password, *, cookie_directory, authenticate=True, pause_2fa=False
    ):
        self.account_name = account
        self.session = IpdSession(account, cookie_directory)
        self.requires_2fa = False
        self.is_trusted_session = False
        self.two_factor_delivery_method = "trusted_device"
        if not authenticate:
            assert password is None and pause_2fa
            return
        assert password and not pause_2fa
        self.requires_2fa = True
        self.session.data["session_token"] = "synthetic-token"
        self.session.cookies.set("synthetic-cookie", "example", domain=".icloud.com", secure=True)
        self.session.save()

    def authenticate(self, *, pause_2fa):
        assert pause_2fa
        assert self.session.cookies.get("synthetic-cookie") == "example"
        self.is_trusted_session = self.session.data.get("trust_token") == "synthetic-trust"
        self.requires_2fa = not self.is_trusted_session

    def request_2fa_code(self):
        return True

    def validate_2fa_code(self, code):
        self.requires_2fa = False
        self.is_trusted_session = True
        self.session.data["trust_token"] = "synthetic-trust"
        self.session.save()
        return True

    def logout(self):
        raise ConnectionError("Simulated offline logout")


def backend(root):
    return ICloudPhotosBackend(root, service_factory=FakeService)


async def test_remembered_session_restores_without_password_and_logout_forgets(tmp_path):
    first = backend(tmp_path)
    pending = await first.login(ACCOUNT, "synthetic-password")
    assert pending.remember and pending.requires_2fa
    assert (await first.submit_2fa_code("123456")).remember
    await first.close()
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert b"synthetic-password" not in path.read_bytes()

    second = backend(tmp_path)
    restored = await second.get_auth_state()
    assert restored.authenticated and restored.remember and restored.account_hint == ACCOUNT
    await second.logout()
    assert not list(tmp_path.iterdir())
    assert not (await backend(tmp_path).get_auth_state()).authenticated


@pytest.mark.parametrize("cancel", [False, True])
async def test_temporary_login_forgets_old_session_and_cleans_only_its_files(tmp_path, cancel):
    old = backend(tmp_path)
    await old.login(ACCOUNT, "synthetic-password")
    await old.submit_2fa_code("123456")
    await old.close()

    # A previous crash may have left a temporary directory. Never open or reuse it.
    unrelated = tmp_path / "once-unrelated"
    unrelated.mkdir()
    sentinel = unrelated / "data.session"
    sentinel.write_bytes(b"unrelated")
    current = backend(tmp_path)
    pending = await current.login(ACCOUNT, "synthetic-password", remember=False)
    assert pending.requires_2fa and not pending.remember and pending.account_hint == ACCOUNT
    assert not any(path.is_file() for path in tmp_path.iterdir())
    temp = Path(current._api.session.session_path).parent.parent
    assert temp.parent == tmp_path and temp != unrelated and list(temp.iterdir())
    if cancel:
        await current.logout()
    else:
        state = await current.submit_2fa_code("123456")
        assert state.authenticated and not state.remember and state.account_key
        assert not (await backend(tmp_path).get_auth_state()).authenticated
        await current.close()
    assert not temp.exists()
    assert sentinel.read_bytes() == b"unrelated"
    restarted = await backend(tmp_path).get_auth_state()
    assert not restarted.authenticated and restarted.account_hint is None


async def test_failed_or_replaced_temporary_session_is_cleaned(tmp_path):
    def fail(*args, **kwargs):
        FakeService(*args, **kwargs)
        raise AuthExpiredError("Synthetic login failed")

    broken = ICloudPhotosBackend(tmp_path, service_factory=fail)
    with pytest.raises(AuthExpiredError):
        await broken.login(ACCOUNT, "synthetic-password", remember=False)
    assert not list(tmp_path.iterdir())

    current = backend(tmp_path)
    await current.login(ACCOUNT, "synthetic-password", remember=False)
    first = Path(current._api.session.session_path).parent.parent
    await current.login(ACCOUNT, "synthetic-password", remember=False)
    assert not first.exists()
    await current.close()
    assert not list(tmp_path.iterdir())


async def test_mock_reports_the_selected_preference():
    demo = MockFaultInjectionBackend(authenticated=False)
    assert not (await demo.login(ACCOUNT, "synthetic-password", remember=False)).remember
    assert not (await demo.submit_2fa_code("123456")).remember
    await demo.close()
    assert not (await demo.get_auth_state()).authenticated

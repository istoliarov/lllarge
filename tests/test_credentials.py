"""Exercise the platform bindings with simulated native libraries only."""

import ctypes as ct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lllarge.platform import credentials


def _mock_windows(monkeypatch, entries):
    api = Mock()
    active = []
    credential = credentials._Credential

    def read(target, kind, flags, result):
        assert kind == 1 and not flags
        if target not in entries:
            return False
        username, value = entries[target]
        buf = ct.create_string_buffer(value)
        cred = credential(UserName=username, CredentialBlobSize=len(value),
                          CredentialBlob=ct.addressof(buf))
        active.extend((cred, buf))
        ct.cast(result, ct.POINTER(ct.POINTER(credential)))[0] = ct.pointer(cred)
        return True

    def write(ptr, flags):
        cred = ct.cast(ptr, ct.POINTER(credential)).contents
        assert not flags and cred.Type == 1 and cred.Persist == 2
        entries[cred.TargetName] = cred.UserName, ct.string_at(
            cred.CredentialBlob, cred.CredentialBlobSize
        )
        return True

    def delete(target, kind, flags):
        assert kind == 1 and not flags
        del entries[target]
        return True

    api.CredReadW.side_effect = read
    api.CredWriteW.side_effect = write
    api.CredDeleteW.side_effect = delete
    api.CredFree.side_effect = lambda _: active.clear()
    monkeypatch.setattr(credentials, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ct, "WinDLL", Mock(return_value=api), raising=False)
    monkeypatch.setattr(ct, "get_last_error", lambda: 1168, raising=False)
    return api


@pytest.mark.parametrize("collision", [False, True])
def test_windows_existing_tokens_and_rotation(monkeypatch, collision):
    account = "github_update_token"
    target = f"{account}@lllarge" if collision else "lllarge"
    other = {"lllarge": ("different", b"unrelated")} if collision else {}
    entries = {target: (account, "synthetic".encode("utf-16-le")), **other}
    api = _mock_windows(monkeypatch, entries)
    assert credentials.read_token() == "synthetic"
    api.CredFree.assert_called()
    credentials.write_token("new-token")
    assert entries[target] == (account, "new-token".encode("utf-16-le"))
    assert credentials.read_token() == "new-token"
    credentials.write_token(None)
    assert credentials.read_token() is None
    credentials.write_token(None)
    assert entries == other


def test_windows_read_failure_never_overwrites(monkeypatch):
    api = _mock_windows(monkeypatch, {})
    monkeypatch.setattr(ct, "get_last_error", lambda: 5)
    with pytest.raises(OSError):
        credentials.write_token("synthetic")
    api.CredWriteW.assert_not_called()


def test_mac_keychain_add_update_read_and_delete(monkeypatch):
    class Constant(ct.c_void_p):
        @classmethod
        def in_dll(cls, dll, name):
            return cls(1)

    sec, cf = Mock(), Mock()
    monkeypatch.setattr(credentials, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(credentials, "c_void_p", Constant)
    loader = Mock(side_effect=lambda path: sec if "Security" in path else cf)
    monkeypatch.setattr(ct, "CDLL", loader)
    cf.CFStringCreateWithCString.return_value = 2
    cf.CFDataCreate.return_value = 3
    cf.CFDictionaryCreate.return_value = 4
    sec.SecItemUpdate.side_effect = [-25300, 0, -25293]
    sec.SecItemAdd.return_value = 0
    sec.SecItemDelete.return_value = 0
    token = b"synthetic"
    buf = ct.create_string_buffer(token)

    def copy_matching(query, result):
        ct.cast(result, ct.POINTER(Constant))[0] = Constant(5)
        return 0

    sec.SecItemCopyMatching.side_effect = copy_matching
    cf.CFDataGetLength.return_value = len(token)
    cf.CFDataGetBytePtr.return_value = ct.addressof(buf)
    credentials.write_token("synthetic")
    cf.CFDataCreate.assert_called_with(None, token, len(token))
    assert credentials.read_token() == "synthetic"
    credentials.write_token("replacement")
    with pytest.raises(OSError):
        credentials.write_token("refused")
    sec.SecItemAdd.assert_called_once()
    sec.SecItemDelete.assert_not_called()
    credentials.write_token(None)
    sec.SecItemDelete.assert_called_once()
    cf.CFRelease.assert_called()

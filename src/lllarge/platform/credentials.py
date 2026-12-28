"""Use the OS credential store for the updater's token, without file-based fallbacks."""

from __future__ import annotations

import ctypes as ct
import sys
from contextlib import ExitStack
from ctypes import POINTER, c_uint32, c_void_p, c_wchar_p

# Preserve the existing generic credential's service and account on both platforms.
_SERVICE = "lllarge"
_ACCOUNT = "github_update_token"
_TARGETS = (_SERVICE, f"{_ACCOUNT}@{_SERVICE}")
_GENERIC = 1
_LOCAL_MACHINE = 2
_NOT_FOUND = 1168
_ERR_SEC_ITEM_NOT_FOUND = -25300


class _Credential(ct.Structure):
    """CREDENTIALW as defined by wincred.h."""

    _fields_ = [
        ("Flags", c_uint32),
        ("Type", c_uint32),
        ("TargetName", c_wchar_p),
        ("Comment", c_wchar_p),
        ("LastWritten", c_uint32 * 2),
        ("CredentialBlobSize", c_uint32),
        ("CredentialBlob", c_void_p),
        ("Persist", c_uint32),
        ("AttributeCount", c_uint32),
        ("Attributes", c_void_p),
        ("TargetAlias", c_wchar_p),
        ("UserName", c_wchar_p),
    ]


class _WindowsVault:
    def __init__(self) -> None:
        api = self.api = ct.WinDLL("Advapi32.dll", use_last_error=True)
        api.CredReadW.argtypes = [c_wchar_p, c_uint32, c_uint32, POINTER(POINTER(_Credential))]
        api.CredWriteW.argtypes = [POINTER(_Credential), c_uint32]
        api.CredDeleteW.argtypes = [c_wchar_p, c_uint32, c_uint32]
        api.CredFree.argtypes = [c_void_p]
        api.CredFree.restype = None

    def _read(self, target: str) -> tuple[bool, str | None]:
        # Older versions may have stored a second entry under account@service.
        ptr = POINTER(_Credential)()
        if not self.api.CredReadW(target, _GENERIC, 0, ct.byref(ptr)):
            error = ct.get_last_error()
            if error == _NOT_FOUND:
                return False, None
            raise OSError(error, "Credential read failed")
        try:
            cred = ptr.contents
            if cred.UserName != _ACCOUNT:
                return True, None
            if not cred.CredentialBlob:
                return True, ""
            blob = ct.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
            return True, blob.decode("utf-16-le")
        finally:
            self.api.CredFree(ptr)

    def read(self) -> str | None:
        for target in _TARGETS:
            _, token = self._read(target)
            if token is not None:
                return token
        return None

    def write(self, token: str | None) -> None:
        for target in _TARGETS:
            present, existing = self._read(target)
            if present and existing is None:
                continue  # Never overwrite or remove another account's credential.
            if token is None:
                if present and not self.api.CredDeleteW(target, _GENERIC, 0):
                    error = ct.get_last_error()
                    if error != _NOT_FOUND:
                        raise OSError(error, "Credential deletion failed")
                continue
            buf = ct.create_string_buffer(token.encode("utf-16-le"))
            cred = _Credential(
                Type=_GENERIC, TargetName=target, UserName=_ACCOUNT, Persist=_LOCAL_MACHINE,
                CredentialBlobSize=len(buf) - 1, CredentialBlob=ct.addressof(buf),
            )
            try:
                if not self.api.CredWriteW(ct.byref(cred), 0):
                    raise OSError(ct.get_last_error(), "Credential write failed")
            finally:
                ct.memset(buf, 0, len(buf))
            return
        if token is not None:
            raise OSError("Credential target in use")


class _MacKeychain:
    def __init__(self) -> None:
        sec = self.sec = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
        cf = self.cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        sec.SecItemCopyMatching.argtypes = [c_void_p, POINTER(c_void_p)]
        sec.SecItemUpdate.argtypes = [c_void_p, c_void_p]
        sec.SecItemAdd.argtypes = [c_void_p, POINTER(c_void_p)]
        sec.SecItemDelete.argtypes = [c_void_p]
        cf.CFStringCreateWithCString.argtypes = [c_void_p, ct.c_char_p, c_uint32]
        cf.CFDataCreate.argtypes = [c_void_p, ct.c_char_p, ct.c_long]
        cf.CFDictionaryCreate.argtypes = [
            c_void_p, POINTER(c_void_p), POINTER(c_void_p), ct.c_long, c_void_p, c_void_p,
        ]
        cf.CFDataGetLength.argtypes = [c_void_p]
        cf.CFDataGetLength.restype = ct.c_long
        cf.CFDataGetBytePtr.argtypes = [c_void_p]
        cf.CFRelease.argtypes = [c_void_p]
        cf.CFRelease.restype = None
        for fn in (cf.CFStringCreateWithCString, cf.CFDataCreate,
                   cf.CFDictionaryCreate, cf.CFDataGetBytePtr):
            fn.restype = c_void_p

    def _query(self, stack: ExitStack, **values: str | bytes | c_void_p) -> int:
        # The dictionary borrows keys/values until the operation returns.
        def own(ptr: int) -> int:
            if not ptr:
                raise MemoryError
            stack.callback(self.cf.CFRelease, ptr)
            return ptr

        def convert(value: str | bytes | c_void_p) -> int | c_void_p:
            if isinstance(value, bytes):
                return own(self.cf.CFDataCreate(None, value, len(value)))
            if isinstance(value, str):
                return own(self.cf.CFStringCreateWithCString(None, value.encode(), 0x08000100))
            return value

        array = c_void_p * len(values)
        keys = array(*(c_void_p.in_dll(self.sec, name) for name in values))
        data = array(*(convert(value) for value in values.values()))
        return own(self.cf.CFDictionaryCreate(None, keys, data, len(values), None, None))

    def _attributes(self) -> dict[str, str | c_void_p]:
        return {
            "kSecClass": c_void_p.in_dll(self.sec, "kSecClassGenericPassword"),
            "kSecAttrService": _SERVICE,
            "kSecAttrAccount": _ACCOUNT,
        }

    def read(self) -> str | None:
        with ExitStack() as stack:
            query = self._query(stack, **self._attributes(),
                                kSecReturnData=c_void_p.in_dll(self.cf, "kCFBooleanTrue"))
            data = c_void_p()
            status = self.sec.SecItemCopyMatching(query, ct.byref(data))
            if status == _ERR_SEC_ITEM_NOT_FOUND:
                return None
            if status or not data:
                raise OSError(status, "Keychain read failed")
            stack.callback(self.cf.CFRelease, data)
            return ct.string_at(
                self.cf.CFDataGetBytePtr(data), self.cf.CFDataGetLength(data)
            ).decode()

    def write(self, token: str | None) -> None:
        with ExitStack() as stack:
            attrs = self._attributes()
            query = self._query(stack, **attrs)
            if token is None:
                status = self.sec.SecItemDelete(query)
                if status == _ERR_SEC_ITEM_NOT_FOUND:
                    return
            else:
                data = token.encode()
                update = self._query(stack, kSecValueData=data)
                status = self.sec.SecItemUpdate(query, update)
                if status == _ERR_SEC_ITEM_NOT_FOUND:
                    entry = self._query(stack, **attrs, kSecValueData=data)
                    status = self.sec.SecItemAdd(entry, None)
            if status:
                raise OSError(status, "Keychain write failed")


def _vault() -> _WindowsVault | _MacKeychain:
    if sys.platform == "win32":
        return _WindowsVault()
    if sys.platform == "darwin":
        return _MacKeychain()
    raise OSError("Native token storage is unavailable on this platform")


def read_token() -> str | None:
    return _vault().read()


def write_token(token: str | None) -> None:
    _vault().write(token)

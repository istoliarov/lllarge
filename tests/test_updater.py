"""Comprehensive unit tests for GitHubUpdater, SHA-256 verification, and Windows self-replace."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest

from lllarge.errors import PermanentAssetError
from lllarge.platform import windows_update
from lllarge.updater import (
    GitHubUpdater,
    TokenStore,
    is_newer_version,
    parse_semver,
    parse_sha256sums,
)


class _MemTokenStore(TokenStore):
    def __init__(self, token: str | None = None, source: str = "keyring") -> None:
        self._token = token
        self._source = source

    def get_keyring_token(self) -> str | None:
        return self._token if self._source == "keyring" else None

    def set_keyring_token(self, token: str | None) -> None:
        self._token = token.strip() if token and token.strip() else None
        self._source = "keyring" if self._token else "none"

    def resolve(self) -> tuple[str | None, str]:
        return self._token, (self._source if self._token else "none")


def test_semver_and_sha256sums_parsing() -> None:
    assert parse_semver("v0.3.0") == (0, 3, 0)
    assert parse_semver("1.12.4") == (1, 12, 4)
    assert is_newer_version("v0.3.1", "0.3.0") is True
    assert is_newer_version("v1.0.0", "0.9.9") is True
    assert is_newer_version("v0.3.0", "0.3.0") is False
    assert is_newer_version("0.2.2", "0.3.0") is False

    h = "a" * 64
    asset = "lllarge-v0.4.0-windows-x64.exe"
    sums = f"{h}  {asset}\n"
    assert parse_sha256sums(sums, asset) == h
    assert parse_sha256sums(f"{h} *{asset}", asset) == h
    assert parse_sha256sums(f"not-a-hash  {asset}", asset) is None


async def test_updater_stops_before_plain_http_redirect(tmp_path) -> None:
    seen = []

    def redirect(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.scheme)
        return httpx2.Response(302, headers={"Location": "http://assets.invalid/download"})

    updater = GitHubUpdater(
        repo="example/app", updates_dir=tmp_path, token_store=_MemTokenStore("synthetic"),
        client_factory=lambda **kw: httpx2.AsyncClient(
            transport=httpx2.MockTransport(redirect), **kw,
        ),
    )
    assert (await updater.check_for_updates()).state == "error"
    assert seen == ["https"]


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect", [False, True])
async def test_check_and_download_verified_release_from_private_repo(
    tmp_path, monkeypatch, redirect,
) -> None:
    exe_payload = b"MZ-FAKE-WINDOWS-EXE-PAYLOAD-" * 4000
    exe_sha = hashlib.sha256(exe_payload).hexdigest()
    sums_text = f"{exe_sha}  lllarge-v0.4.0-windows-x64.exe\n"
    seen_auth_headers: list[tuple[str, str | None]] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        seen_auth_headers.append((request.url.host, request.headers.get("authorization")))
        if redirect and request.url.host == "api.github.com" and "/assets/" in request.url.path:
            return httpx2.Response(
                302, headers={"Location": f"https://assets.invalid{request.url.path}"},
            )
        if request.url.path.endswith("/releases/latest"):
            return httpx2.Response(
                200,
                json={
                    "tag_name": "v0.4.0",
                    "name": "lllarge v0.4.0",
                    "body": "Release notes",
                    "html_url": "https://github.com/istoliarov/lllarge/releases/tag/v0.4.0",
                    "published_at": "2026-12-26T20:00:00Z",
                    "assets": [
                        {
                            "name": "lllarge-v0.4.0-windows-x64.exe",
                            "size": len(exe_payload),
                            "url": "https://api.github.com/repos/istoliarov/lllarge/releases/assets/101",
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "size": len(sums_text),
                            "url": "https://api.github.com/repos/istoliarov/lllarge/releases/assets/102",
                        },
                    ],
                },
            )
        if request.url.path.endswith("/assets/102"):
            assert request.headers.get("accept") == "application/octet-stream"
            return httpx2.Response(200, text=sums_text)
        if request.url.path.endswith("/assets/101"):
            assert request.headers.get("accept") == "application/octet-stream"
            return httpx2.Response(200, content=exe_payload)
        return httpx2.Response(404)

    transport = httpx2.MockTransport(_handler)
    updater = GitHubUpdater(
        repo="istoliarov/lllarge",
        updates_dir=tmp_path / "updates",
        current_version="0.3.0",
        token_store=_MemTokenStore("ghp_secret_test"),
        client_factory=lambda **kw: httpx2.AsyncClient(transport=transport, **kw),
        is_frozen=False,
    )

    info = await updater.check_for_updates()
    assert info.update_available is True
    assert info.latest_version == "0.4.0"
    assert info.token_configured is True
    assert info.token_source == "keyring"

    progress_events: list[tuple[int, int]] = []
    downloaded = await updater.download_update(
        on_progress=lambda d, t: progress_events.append((d, t))
    )
    assert downloaded.exists()
    assert downloaded.read_bytes() == exe_payload
    assert not (tmp_path / "updates" / "lllarge-v0.4.0-windows-x64.exe.part").exists()
    assert progress_events and progress_events[-1][0] == len(exe_payload)
    assert [h for host, h in seen_auth_headers if host == "api.github.com"] == [
        "Bearer ghp_secret_test"
    ] * 3
    assert [h for host, h in seen_auth_headers if host == "assets.invalid"] == (
        [None, None] if redirect else []
    )
    # Dev mode (is_frozen=False) must NOT launch self-replace
    assert updater.launch_self_replace(downloaded) is False
    assert not updater.previous_apply_failed()
    (updater.updates_dir / "apply-0.3.9.failed").write_text("busy")
    assert not updater.previous_apply_failed()
    (updater.updates_dir / "apply-0.4.0.failed").write_text("launch-failed")
    assert updater.previous_apply_failed()

    # A previous failure must still allow a manual, verified retry.
    schedule = Mock()
    monkeypatch.setattr("lllarge.updater.schedule_update", schedule)
    monkeypatch.setattr(sys, "platform", "win32")
    updater._is_frozen = True
    with pytest.raises(PermanentAssetError):
        updater.launch_self_replace(tmp_path / "different.exe")
    schedule.assert_not_called()
    assert updater.launch_self_replace(downloaded)
    assert updater.last_info.state == "applying"
    assert schedule.call_args.kwargs["expected_sha"] == exe_sha
    assert schedule.call_args.kwargs["downloaded"] == downloaded
    with pytest.raises(PermanentAssetError):
        updater.launch_self_replace(downloaded)
    schedule.assert_called_once()


@pytest.mark.parametrize("failure", ["checksum", "helper_exit", "helper_timeout"])
def test_helper_must_start_before_old_app_exits(tmp_path, monkeypatch, failure):
    target = tmp_path / "test app.exe"
    target.write_bytes(b"original")
    downloaded = tmp_path / "input.exe"
    downloaded.write_bytes(b"candidate")
    expected = hashlib.sha256(downloaded.read_bytes()).hexdigest()
    if failure == "checksum":
        downloaded.write_bytes(b"damaged")
    child = Mock()
    child.poll.return_value = None if failure == "helper_timeout" else 1
    popen = Mock(return_value=child)
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(windows_update.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(windows_update.subprocess, "Popen", popen)
    monkeypatch.setattr(windows_update, "HELPER_TIMEOUT", 0)
    with pytest.raises(PermanentAssetError):
        windows_update.schedule_update(
            target=target, downloaded=downloaded, expected_sha=expected,
            failure_marker=tmp_path / "failed", args=["--no-browser"],
        )
    if failure == "checksum":
        popen.assert_not_called()
    else:
        popen.assert_called_once()
        assert popen.call_args.kwargs["creationflags"] == 0x08000000
        command = popen.call_args.args[0]
        assert command[0].endswith("powershell.exe")
        assert str(target) not in command[-1]
        assert "tasklist" not in command[-1].lower()
        if failure == "helper_timeout":
            child.terminate.assert_called_once()
            child.wait.assert_called_once()
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".lllarge-update-*"))


@pytest.mark.asyncio
async def test_download_rejects_corrupted_sha256_and_handles_auth_errors(tmp_path: Path) -> None:
    bad_payload = b"CORRUPTED-BYTES"
    expected_sha = "0" * 64

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/releases/latest"):
            return httpx2.Response(
                200,
                json={
                    "tag_name": "v0.9.0",
                    "assets": [
                        {
                            "name": "lllarge-v0.9.0-windows-x64.exe",
                            "size": len(bad_payload),
                            "url": "https://api.github.com/repos/istoliarov/lllarge/releases/assets/201",
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "size": 100,
                            "url": "https://api.github.com/repos/istoliarov/lllarge/releases/assets/202",
                        },
                    ],
                },
            )
        if request.url.path.endswith("/assets/202"):
            return httpx2.Response(200, text=f"{expected_sha}  lllarge-v0.9.0-windows-x64.exe\n")
        if request.url.path.endswith("/assets/201"):
            return httpx2.Response(200, content=bad_payload)
        return httpx2.Response(404)

    transport = httpx2.MockTransport(_handler)
    updater = GitHubUpdater(
        repo="istoliarov/lllarge",
        updates_dir=tmp_path / "updates",
        current_version="0.3.0",
        token_store=_MemTokenStore("tok"),
        client_factory=lambda **kw: httpx2.AsyncClient(transport=transport, **kw),
        is_frozen=False,
    )

    with pytest.raises(PermanentAssetError, match="SHA-256"):
        await updater.download_update()
    assert not (tmp_path / "updates" / "lllarge-v0.9.0-windows-x64.exe.part").exists()
    assert not (tmp_path / "updates" / "lllarge-v0.9.0-windows-x64.exe").exists()

    # 404 without token explains private repo token requirement
    t_404 = httpx2.MockTransport(lambda req: httpx2.Response(404))
    u_no_tok = GitHubUpdater(
        repo="istoliarov/lllarge",
        updates_dir=tmp_path / "updates2",
        current_version="0.3.0",
        token_store=_MemTokenStore(None, "none"),
        client_factory=lambda **kw: httpx2.AsyncClient(transport=t_404, **kw),
    )
    info404 = await u_no_tok.check_for_updates()
    assert info404.state == "error"
    assert info404.error and "токен" in info404.error.lower()

    # 401 reports rejected token
    t_401 = httpx2.MockTransport(lambda req: httpx2.Response(401))
    u_bad_tok = GitHubUpdater(
        repo="istoliarov/lllarge",
        updates_dir=tmp_path / "updates3",
        current_version="0.3.0",
        token_store=_MemTokenStore("bad"),
        client_factory=lambda **kw: httpx2.AsyncClient(transport=t_401, **kw),
    )
    info401 = await u_bad_tok.check_for_updates()
    assert info401.state == "error"
    assert info401.error and "401" in info401.error


@pytest.mark.parametrize("problem", ["missing", "unavailable", "malformed", "other", "wrong_url"])
async def test_no_install_without_matching_checksum(tmp_path: Path, problem: str):
    name = "lllarge-v9.0.0-windows-x64.exe"
    assets_url = "https://api.github.com/repos/example/app/releases/assets/"
    calls = []

    def handle(request: httpx2.Request):
        calls.append(request.url.path)
        if request.url.path.endswith("/latest"):
            assets = [{"name": name, "url": assets_url + "1", "size": 8}]
            if problem != "missing":
                url = "https://example.invalid/sums" if problem == "wrong_url" else assets_url + "2"
                assets.append({"name": "SHA256SUMS.txt", "url": url})
            return httpx2.Response(200, json={"tag_name": "v9.0.0", "assets": assets})
        if problem == "unavailable":
            return httpx2.Response(404)
        if problem == "malformed":
            return httpx2.Response(200, text="invalid checksum")
        return httpx2.Response(200, text="0" * 64 + "  other.exe")

    updater = GitHubUpdater(
        repo="example/app", updates_dir=tmp_path, token_store=_MemTokenStore(),
        client_factory=lambda **kw: httpx2.AsyncClient(
            transport=httpx2.MockTransport(handle), **kw,
        ),
    )
    with pytest.raises(PermanentAssetError):
        await updater.download_update()
    assert updater.last_info.state == "error"
    assert not any(c.endswith(("/1", "/sums")) for c in calls)
    assert list(tmp_path.iterdir()) == []

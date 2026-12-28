"""GitHub Releases updater & self-updater with private-repo token support and SHA-256 check."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
from pydantic import BaseModel

from lllarge import __version__
from lllarge.errors import PermanentAssetError, TransientNetworkError
from lllarge.platform.credentials import read_token, write_token
from lllarge.platform.windows_update import schedule_update

logger = logging.getLogger("lllarge.updater")

GITHUB_API_VERSION = "2022-11-28"
UPDATE_CHUNK_BYTES = 256 * 1024

_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


class UpdateInfo(BaseModel):
    current_version: str
    latest_version: str | None = None
    update_available: bool = False
    release_name: str | None = None
    release_notes: str | None = None
    release_url: str | None = None
    published_at: str | None = None
    asset_name: str | None = None
    asset_size: int | None = None
    asset_api_url: str | None = None
    checksum_api_url: str | None = None
    checked_at: str | None = None
    token_configured: bool = False
    token_source: str = "none"  # keyring | env | git_credential | none
    is_frozen: bool = False
    state: str = "idle"  # idle | checking | available | downloading | ready | applying | error
    downloaded_path: str | None = None
    install_on_exit: bool = False
    error: str | None = None


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse SemVer string like 'v0.3.0' or '0.2.2' into (major, minor, patch)."""
    m = _SEMVER_RE.fullmatch(version.strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if latest SemVer is strictly greater than current."""
    return parse_semver(latest) > parse_semver(current)


def parse_sha256sums(text: str, asset_name: str) -> str | None:
    """Extract expected lowercase SHA-256 hex digest for asset_name from SHA256SUMS.txt."""
    target = asset_name.lower()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) >= 2:
            digest = parts[0].lower()
            fname = parts[-1].lstrip("*").lower()
            if fname == target and re.fullmatch(r"[0-9a-f]{64}", digest):
                return digest
    return None


class TokenStore:
    """Secure GitHub token storage via OS keyring with env & git-credential fallback."""

    def get_keyring_token(self) -> str | None:
        try:
            val = read_token()
            return val.strip() if val and val.strip() else None
        except Exception as exc:
            logger.debug("Keyring read unavailable: %s", type(exc).__name__)
            return None

    def set_keyring_token(self, token: str | None) -> None:
        write_token((token or "").strip() or None)

    def get_git_credential_token(self) -> str | None:
        """Read cached github.com token from Windows/macOS Git Credential Manager if present."""
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                text=True,
                capture_output=True,
                timeout=3.0,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
                creationflags=creation_flags,
            )
            if proc.returncode != 0:
                return None
            for line in proc.stdout.splitlines():
                if line.startswith("password="):
                    val = line.split("=", 1)[1].strip()
                    return val or None
        except Exception:
            return None
        return None

    def resolve(self) -> tuple[str | None, str]:
        """Return (token, source) without ever logging the token value."""
        kr = self.get_keyring_token()
        if kr:
            return kr, "keyring"
        env_tok = os.environ.get("LLLARGE_GITHUB_TOKEN", "").strip()
        if env_tok:
            return env_tok, "env"
        gcm = self.get_git_credential_token()
        if gcm:
            return gcm, "git_credential"
        return None, "none"


async def _guard_github_request(request: httpx2.Request) -> None:
    """Apply the same checks to each hop of GitHub's signed download redirects."""
    url = request.url
    if url.scheme != "https":
        raise PermanentAssetError("GitHub перенаправил запрос на незащищённое соединение.")
    if url.host != "api.github.com" or url.port not in (None, 443):
        request.headers.pop("Authorization", None)


class GitHubUpdater:
    """Checks GitHub Releases, downloads with SHA-256 verification, and applies Windows updates."""

    def __init__(
        self,
        *,
        repo: str,
        updates_dir: Path,
        current_version: str = __version__,
        token_store: TokenStore | None = None,
        client_factory: Callable[..., httpx2.AsyncClient] | None = None,
        is_frozen: bool | None = None,
    ) -> None:
        self.repo = repo
        self.updates_dir = Path(updates_dir)
        self.updates_dir.mkdir(parents=True, exist_ok=True)
        self.current_version = current_version
        self._verified_update: tuple[Path, str] | None = None
        self.token_store = token_store or TokenStore()
        self._client_factory = client_factory or httpx2.AsyncClient
        self._is_frozen = bool(getattr(sys, "frozen", False)) if is_frozen is None else is_frozen
        self.last_info = UpdateInfo(
            current_version=self.current_version,
            is_frozen=self._is_frozen,
        )

    def _client(self, timeout: float) -> httpx2.AsyncClient:
        return self._client_factory(
            timeout=timeout, follow_redirects=True,
            event_hooks={"request": [_guard_github_request]},
        )

    def _headers(
        self,
        token: str | None,
        accept: str = "application/vnd.github+json",
    ) -> dict[str, str]:
        h = {
            "Accept": accept,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": f"lllarge/{self.current_version}",
        }
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def get_status(self) -> UpdateInfo:
        token, source = self.token_store.resolve()
        self.last_info.token_configured = bool(token)
        self.last_info.token_source = source
        self.last_info.is_frozen = self._is_frozen
        return self.last_info

    def save_token(self, token: str | None) -> UpdateInfo:
        self.token_store.set_keyring_token(token)
        return self.get_status()

    async def check_for_updates(self) -> UpdateInfo:
        if self.last_info.state in ("downloading", "applying"):
            return self.last_info
        self.last_info = UpdateInfo(
            current_version=self.current_version, state="checking", is_frozen=self._is_frozen
        )
        token, source = await asyncio.to_thread(self.token_store.resolve)
        self.last_info.token_configured = bool(token)
        self.last_info.token_source = source

        url = f"https://api.github.com/repos/{self.repo}/releases/latest"
        try:
            async with self._client(20.0) as client:
                resp = await client.get(url, headers=self._headers(token))
        except Exception:
            self.last_info.state = "error"
            self.last_info.error = "Не удалось подключиться к GitHub."
            return self.last_info

        now = datetime.now(UTC).isoformat(timespec="seconds")
        if resp.status_code == 404:
            self.last_info.state = "error"
            self.last_info.checked_at = now
            self.last_info.error = (
                "Репозиторий приватный или релизов нет — укажите GitHub токен "
                "(Contents: Read-only) в настройках."
                if not token
                else "Релизы не найдены или у токена нет доступа к репозиторию."
            )
            return self.last_info
        if resp.status_code in (401, 403):
            self.last_info.state = "error"
            self.last_info.checked_at = now
            self.last_info.error = "GitHub отклонил токен (HTTP 401/403). Проверьте права токена."
            return self.last_info
        if resp.status_code >= 400:
            self.last_info.state = "error"
            self.last_info.checked_at = now
            self.last_info.error = f"Ошибка GitHub API (HTTP {resp.status_code})."
            return self.last_info

        data: dict[str, Any] = resp.json()
        tag = str(data.get("tag_name") or "").removeprefix("v")
        assets = data.get("assets") or []

        exe_asset = next(
            (a for a in assets if a.get("name") == f"lllarge-v{tag}-windows-x64.exe"),
            None,
        )
        sum_asset = next(
            (a for a in assets if str(a.get("name", "")).upper() == "SHA256SUMS.TXT"),
            None,
        )

        avail = bool(
            not data.get("draft") and not data.get("prerelease")
            and is_newer_version(tag, self.current_version)
        )
        self.last_info = UpdateInfo(
            current_version=self.current_version,
            latest_version=tag or None,
            update_available=avail,
            release_name=data.get("name") or f"v{tag}",
            release_notes=data.get("body") or "",
            release_url=data.get("html_url"),
            published_at=data.get("published_at"),
            asset_name=exe_asset.get("name") if exe_asset else None,
            asset_size=int(exe_asset.get("size", 0)) if exe_asset else None,
            asset_api_url=exe_asset.get("url") if exe_asset else None,
            checksum_api_url=sum_asset.get("url") if sum_asset else None,
            checked_at=now,
            token_configured=bool(token),
            token_source=source,
            is_frozen=self._is_frozen,
            state="available" if avail else "idle",
            error=None,
        )
        return self.last_info

    async def download_update(
        self,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> Path:
        """Stream-download latest Windows .exe via GitHub API and verify SHA-256."""
        info = self.last_info
        if not info.update_available or not info.asset_api_url or not info.asset_name:
            info = await self.check_for_updates()
        if not info.update_available or not info.asset_api_url or not info.asset_name:
            raise PermanentAssetError("Нет доступного обновления для скачивания.")

        if self.last_info.state in ("downloading", "applying"):
            raise PermanentAssetError("Обновление уже запущено.")
        self.last_info.state = "downloading"
        self._verified_update = None
        self.last_info.error = None
        self.last_info.downloaded_path = None

        expected_sha: str | None = None
        part_path = self.updates_dir / f"{info.asset_name}.part"
        final_path = self.updates_dir / info.asset_name

        try:
            asset_prefix = re.escape(f"https://api.github.com/repos/{self.repo}/releases/assets/")
            if not info.checksum_api_url:
                raise PermanentAssetError("Релиз не содержит SHA256SUMS.txt для проверки SHA-256.")
            if not all(
                re.fullmatch(asset_prefix + r"[0-9]+", url)
                for url in (info.asset_api_url, info.checksum_api_url)
            ):
                raise PermanentAssetError("Некорректная ссылка на файл релиза GitHub.")
            token, _ = await asyncio.to_thread(self.token_store.resolve)
            async with self._client(180.0) as client:
                r_sum = await client.get(
                    info.checksum_api_url,
                    headers=self._headers(token, accept="application/octet-stream"),
                )
                if r_sum.status_code == 200:
                    expected_sha = parse_sha256sums(r_sum.text, info.asset_name)
                if not expected_sha:
                    raise PermanentAssetError("Не удалось получить SHA-256 для файла обновления.")

                # 2. Stream-download the binary asset via API URL (works for private repos!)
                hasher = hashlib.sha256()
                total = info.asset_size or 0
                done = 0

                async with client.stream(
                    "GET",
                    info.asset_api_url,
                    headers=self._headers(token, accept="application/octet-stream"),
                ) as resp:
                    if resp.status_code != 200:
                        raise TransientNetworkError(
                            f"Ошибка скачивания релиза (HTTP {resp.status_code}).",
                            http_status=resp.status_code,
                        )
                    if total <= 0:
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            total = int(cl)
                    with open(part_path, "wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=UPDATE_CHUNK_BYTES):
                            fh.write(chunk)
                            hasher.update(chunk)
                            done += len(chunk)
                            if on_progress:
                                on_progress(done, max(total, done))

            actual_sha = hasher.hexdigest().lower()
            if actual_sha != expected_sha:
                raise PermanentAssetError(
                    f"Контрольная сумма SHA-256 не совпала (ожидалось {expected_sha[:12]}…, "
                    f"получено {actual_sha[:12]}…)."
                )

            if not done or (total and total != done):
                raise PermanentAssetError("Размер файла обновления не совпадает с ожидаемым.")
            os.replace(part_path, final_path)
            self._verified_update = (final_path, expected_sha)
            self.last_info.state = "ready"
            self.last_info.downloaded_path = str(final_path)
            return final_path
        except (Exception, asyncio.CancelledError) as exc:
            part_path.unlink(missing_ok=True)
            self.last_info.state = "error"
            self.last_info.error = (
                str(exc) if isinstance(exc, (PermanentAssetError, TransientNetworkError))
                else "Ошибка скачивания обновления."
            )
            raise

    def _failure_marker(self) -> Path:
        version = ".".join(map(str, parse_semver(self.last_info.latest_version or "")))
        return self.updates_dir / f"apply-{version}.failed"

    def previous_apply_failed(self) -> bool:
        """Stop an automatic restart loop, but allow a manual retry or a later release."""
        return self._failure_marker().exists()

    def launch_self_replace(self, downloaded_exe: Path, *, restart: bool = True) -> bool:
        """Ask the caller to exit only after a verified handoff to the Windows helper."""
        if not self._is_frozen or sys.platform != "win32":
            return False

        verified = self._verified_update
        if self.last_info.state != "ready" or not verified or verified[0] != downloaded_exe:
            raise PermanentAssetError("Сначала скачайте и проверьте обновление.")
        try:
            schedule_update(
                target=Path(sys.executable), downloaded=downloaded_exe, expected_sha=verified[1],
                failure_marker=self._failure_marker(), args=sys.argv[1:], restart=restart,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise PermanentAssetError(
                "Не удалось подготовить обновление. Проверьте доступ к папке приложения "
                "и свободное место на диске."
            ) from exc
        self.last_info.state = "applying"
        return True

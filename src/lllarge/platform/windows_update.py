"""Hand off a verified Windows release before the PyInstaller processes exit."""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from ctypes import wintypes
from pathlib import Path

from lllarge.errors import PermanentAssetError
from lllarge.i18n import tr

logger = logging.getLogger("lllarge.updater")
HELPER_TIMEOUT = 15.0


def notify_update_ready() -> None:
    """Acknowledge startup to this update's helper, without opening a file from the env."""
    name = os.environ.pop("LLLARGE_UPDATE_READY", "")
    if sys.platform != "win32" or not re.fullmatch(r"Local\\lllarge-update-[a-f0-9]{32}", name):
        return
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.OpenEventW.restype = wintypes.HANDLE
        kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenEventW(0x0002, False, name)  # EVENT_MODIFY_STATE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.SetEvent(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)
    except OSError:
        logger.warning(tr("msg.update_unconfirmed"))


def _sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def schedule_update(
    *,
    target: Path,
    downloaded: Path,
    expected_sha: str,
    failure_marker: Path,
    args: list[str],
    restart: bool = True,
) -> subprocess.Popen[bytes]:
    """Prepare on the target volume. Only return once the helper holds our process handle."""
    if (
        target.is_symlink()
        or target.parent.is_symlink()
        or target.parent.is_junction()
        or downloaded.is_symlink()
        or target.samefile(downloaded)
    ):
        raise PermanentAssetError(tr("msg.invalid_app_path"))
    target = target.resolve(strict=True)
    stage = Path(tempfile.mkdtemp(dir=target.parent, prefix=".lllarge-update-"))
    candidate = stage / "candidate.exe"
    ready = stage / "helper.ready"
    process = None
    try:
        # Consume only our verified release artifact. On the same drive this is
        # just a rename, so successful updates do not accumulate cached EXEs.
        if _sha256(downloaded) != expected_sha:
            raise PermanentAssetError(tr("msg.update_changed"))
        shutil.move(downloaded, candidate)
        if _sha256(candidate) != expected_sha:
            raise PermanentAssetError(tr("msg.invalid_update"))

        # Keep paths and CLI arguments out of the PowerShell code. In particular,
        # spaces, %, quotes and shell metacharacters must remain literal data.
        body = Path(__file__).with_name("apply_update.ps1").read_text(encoding="utf-8")
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith(("_PYI_", "LLLARGE_UPDATE_"))
        }
        env.update(
            PYINSTALLER_RESET_ENVIRONMENT="1",
            LLLARGE_UPDATE_PID=str(os.getpid()),
            LLLARGE_UPDATE_PARENT=str(os.getppid()),
            LLLARGE_UPDATE_TARGET=str(target),
            LLLARGE_UPDATE_STAGE=str(stage),
            LLLARGE_UPDATE_OLD_SHA=_sha256(target),
            LLLARGE_UPDATE_SHA=expected_sha,
            LLLARGE_UPDATE_FAILURE=str(failure_marker.absolute()),
            LLLARGE_UPDATE_ARGS=subprocess.list2cmdline(args),
            LLLARGE_UPDATE_RESTART="1" if restart else "0",
            LLLARGE_UPDATE_SILENT="1" if "--no-browser" in args else "0",
            LLLARGE_UPDATE_MSG_SHUTDOWN=tr("update.shutdown"),
            LLLARGE_UPDATE_MSG_BUSY=tr("update.busy"),
            LLLARGE_UPDATE_MSG_STARTUP=tr("update.startup"),
            LLLARGE_UPDATE_MSG_ROLLBACK=tr("update.rollback"),
            LLLARGE_UPDATE_MSG_FAILED=tr("update.failed"),
        )
        process = subprocess.Popen(
            [
                str(shell),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                body,
            ],
            env=env,
            close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + HELPER_TIMEOUT
        while process.poll() is None and time.monotonic() < deadline:
            if ready.is_file():
                return process
            time.sleep(0.05)
        raise PermanentAssetError(tr("msg.installer_failed"))
    except Exception:
        # This process is still alive, so the helper cannot have begun replacing it.
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        for owned in (candidate, ready):
            with suppress(OSError):
                owned.unlink()
        with suppress(OSError):
            stage.rmdir()
        raise

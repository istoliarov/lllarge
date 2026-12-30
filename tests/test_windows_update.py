"""Run the Windows updater against synthetic executables in a private test directory."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows update helper")

# The helper must outlive the process that schedules the update. Keep the latter
# alive until pytest has a handle to the helper and can safely wait for its exit.
_OLD_PROCESS = """
import hashlib, sys
from pathlib import Path
from lllarge.platform.windows_update import schedule_update

target, downloaded, marker = map(Path, sys.argv[1:4])
helper = schedule_update(
    target=target, downloaded=downloaded, failure_marker=marker, args=sys.argv[4:],
    restart=not (target.parent / "defer").exists(),
    expected_sha=hashlib.sha256(downloaded.read_bytes()).hexdigest(),
)
print(helper.pid, flush=True)
sys.stdin.readline()
"""

# A windowless test double records the actual launch arguments before signalling
# readiness. It has no dependency on the application, its data, or the network.
_NEW_PROCESS = """
using System;
using System.IO;
using System.Threading;
class TestApp {
    static int Main(string[] args) {
        try {
            string root = AppDomain.CurrentDomain.BaseDirectory;
            string reset = Environment.GetEnvironmentVariable("PYINSTALLER_RESET_ENVIRONMENT");
            File.WriteAllLines(Path.Combine(root, "started.txt"), args);
            if (reset != "1" || File.Exists(Path.Combine(root, "simulate-crash"))) return 1;
            string name = Environment.GetEnvironmentVariable("LLLARGE_UPDATE_READY");
            using (var ready = EventWaitHandle.OpenExisting(name)) ready.Set();
            return 0;
        } catch { return 2; }
    }
}
"""


def _compile_test_app(exe: Path) -> None:
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    source = exe.with_suffix(".cs")
    source.write_text(_NEW_PROCESS, encoding="ascii")
    subprocess.run(
        [compiler, "/nologo", "/target:winexe", f"/out:{exe}", source],
        cwd=exe.parent,
        check=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
        env={**os.environ, "TEMP": str(exe.parent), "TMP": str(exe.parent)},
    )


def _apply(target: Path, download: Path, marker: Path, args: list[str], *, tamper: bool) -> None:
    import _winapi

    with subprocess.Popen(
        [sys.executable, "-c", _OLD_PROCESS, target, download, marker, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as app:
        helper_pid = int(app.stdout.readline())
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, helper_pid)
        try:
            # This handle denies delete sharing even after the old process exits,
            # as a bootloader or an antivirus scanner can do during a real update.
            with target.open("rb") as locked:
                app.communicate("\n", timeout=10)
                assert app.returncode == 0
                assert _winapi.WaitForSingleObject(handle, 700) == _winapi.WAIT_TIMEOUT
                assert locked.read() == b"old application"
                if tamper:
                    (candidate,) = target.parent.glob(".lllarge-update-*/candidate.exe")
                    candidate.write_bytes(b"changed after verification")
            assert _winapi.WaitForSingleObject(handle, 25_000) == _winapi.WAIT_OBJECT_0
        finally:
            _winapi.CloseHandle(handle)


@pytest.mark.parametrize("scenario", ["invalid", "early_exit", "success", "tamper", "defer"])
def test_windows_update_after_temporary_lock(tmp_path: Path, scenario: str) -> None:
    folder = tmp_path / "Тест & 100% ! [1] '"
    folder.mkdir()
    target = folder / "test app.exe"
    target.write_bytes(b"old application")
    existing_backup = target.with_suffix(".exe.bak")
    existing_backup.write_bytes(b"unrelated backup")
    marker = tmp_path / "failed.txt"
    download = tmp_path / "download.exe"
    args = ["--no-browser", "--mock", "--data-dir", str(folder / "Данные & %TEMP% !")]
    if scenario in {"invalid", "tamper"}:
        download.write_bytes(b"invalid executable")
    else:
        _compile_test_app(download)
    if scenario == "early_exit":
        (folder / "simulate-crash").touch()
    if scenario == "defer":
        (folder / "defer").touch()
    candidate = download.read_bytes()

    _apply(target, download, marker, args, tamper=scenario == "tamper")

    if scenario in {"success", "early_exit"}:
        assert (folder / "started.txt").read_text(encoding="utf-8-sig").splitlines() == args
    if scenario == "defer":
        assert not (folder / "started.txt").exists()
    if scenario in {"success", "defer"}:
        assert target.read_bytes() == candidate
        assert not marker.exists()
    else:
        assert target.read_bytes() == b"old application"
        reason = "validation-failed" if scenario == "tamper" else "launch-failed"
        assert marker.read_text(encoding="ascii") == reason
    assert existing_backup.read_bytes() == b"unrelated backup"
    assert not list(folder.glob(".lllarge-update-*"))

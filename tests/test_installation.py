"""Use synthetic executables and mock the Windows shell and all known folders."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lllarge.platform import installation as setup


@pytest.fixture
def folders(tmp_path, monkeypatch):
    portable = tmp_path / "Откуда угодно" / "версия 1.exe"
    portable.parent.mkdir()
    portable.write_bytes(b"synthetic portable exe")
    programs = tmp_path / "Local" / "Programs"
    target = programs / "lllarge" / "lllarge.exe"
    desktop = tmp_path / "Облако & 100%" / "Рабочий стол" / "lllarge.lnk"
    menu = tmp_path / "Программы" / "lllarge.lnk"
    monkeypatch.setattr(setup, "_running_executable", lambda: portable)
    monkeypatch.setattr(setup.platformdirs, "user_bin_path", lambda: programs)
    monkeypatch.setattr(setup.platformdirs, "user_desktop_path", lambda: desktop.parent)
    monkeypatch.setattr(setup.platformdirs, "user_applications_path", lambda: menu.parent)
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Fake Windows"))
    monkeypatch.setattr(setup.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    def shell(args, **kwargs):
        env = kwargs["env"]
        assert Path(args[0]).is_relative_to(tmp_path / "Fake Windows")
        assert "-NoProfile" in args and "-NonInteractive" in args
        assert str(tmp_path) not in args[-1]
        assert kwargs["creationflags"] == 0x08000000
        assert env["LLLARGE_TARGET"] == str(target)
        path = Path(env["LLLARGE_LINK"])
        assert path.is_relative_to(tmp_path) and path.name == "lllarge.lnk"
        if env["LLLARGE_CREATE"] == "1":
            with path.open("x", encoding="utf-8") as stream:
                stream.write(str(target))
        valid = path.read_text(encoding="utf-8") == str(target)
        return SimpleNamespace(returncode=0 if valid else 2)

    monkeypatch.setattr(setup.subprocess, "run", shell)
    return portable, target, desktop, menu


def test_source_launch_does_not_touch_known_folders(monkeypatch):
    monkeypatch.delattr(setup.sys, "frozen", raising=False)
    monkeypatch.setattr(setup, "_target", Mock(side_effect=AssertionError))
    assert setup.install_status() == {
        "available": False,
        "installed": False,
        "running_installed": False,
        "path": None,
    }
    with pytest.raises(setup.InstallationError):
        setup.install_for_current_user()


def test_install_copy_and_repair_shortcuts_after_update(folders, monkeypatch):
    portable, target, desktop, menu = folders
    assert setup.install_status()["available"]
    assert not target.parent.exists() and not desktop.parent.exists()
    assert setup.install_for_current_user() == {
        "available": True,
        "installed": True,
        "running_installed": False,
        "path": str(target),
    }
    assert portable.read_bytes() == target.read_bytes() == b"synthetic portable exe"
    for link in (desktop, menu):
        assert link.read_text(encoding="utf-8") == str(target)

    # A second invocation preserves existing files, even from the portable copy.
    prevent_copy = Mock(side_effect=AssertionError)
    monkeypatch.setattr(setup.shutil, "copyfile", prevent_copy)
    assert setup.install_for_current_user()["installed"]
    target.write_bytes(b"synthetic updated exe")
    desktop.unlink()
    with pytest.raises(setup.InstallationError):
        setup.install_for_current_user()
    assert not desktop.exists()
    monkeypatch.setattr(setup, "_running_executable", lambda: target)
    assert setup.install_status()["running_installed"]
    assert setup.install_for_current_user()["installed"]
    assert target.read_bytes() == b"synthetic updated exe"
    assert desktop.read_text(encoding="utf-8") == str(target)
    prevent_copy.assert_not_called()


@pytest.mark.parametrize("conflict", [1, 2, 3])
def test_never_replace_foreign_exe_or_shortcut(folders, conflict, tmp_path):
    existing = folders[conflict]
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"unrelated")
    with pytest.raises(setup.InstallationError):
        setup.install_for_current_user()
    assert existing.read_bytes() == b"unrelated"
    assert all(not p.exists() for p in folders[1:] if p != existing)
    assert not list(tmp_path.rglob(".lllarge-*"))


def test_incomplete_copy_is_never_published(folders, monkeypatch):
    def truncated(_source, copy):
        copy.write_bytes(b"truncated")

    monkeypatch.setattr(setup.shutil, "copyfile", truncated)
    with pytest.raises(setup.InstallationError, match="контрольную сумму"):
        setup.install_for_current_user()
    assert all(not p.exists() for p in folders[1:])
    assert folders[0].read_bytes() == b"synthetic portable exe"


def test_shell_failure_keeps_original_and_hides_paths(folders, monkeypatch):
    monkeypatch.setattr(setup.subprocess, "run", Mock(side_effect=OSError("private path")))
    with pytest.raises(setup.InstallationError) as failure:
        setup.install_for_current_user()
    assert "private" not in str(failure.value)
    assert all(not p.exists() for p in folders[1:])
    assert folders[0].read_bytes() == b"synthetic portable exe"


def test_restart_only_launches_verified_copy_with_independent_environment(folders, monkeypatch):
    portable, target, *_ = folders
    setup.install_for_current_user()
    data = portable.parent / "isolated & separate"
    spawn = Mock()
    monkeypatch.setattr(setup.subprocess, "Popen", spawn)
    setup.launch_installed(data_dir=data, port=18765, browser=True, no_browser=False)
    spawn.assert_called_once()
    args, options = spawn.call_args
    assert args[0] == [str(target), "--data-dir", str(data), "--port", "18765", "--browser"]
    assert options["cwd"] == target.parent
    assert options["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert options["close_fds"] and not options.get("shell")


@pytest.mark.parametrize("reason", ["missing", "changed", "running_installed"])
def test_restart_rechecks_the_installed_executable(folders, monkeypatch, reason):
    portable, target, *_ = folders
    if reason != "missing":
        setup.install_for_current_user()
        if reason == "changed":
            target.write_bytes(b"unrelated")
        else:
            monkeypatch.setattr(setup, "_running_executable", lambda: target)
    spawn = Mock()
    monkeypatch.setattr(setup.subprocess, "Popen", spawn)
    with pytest.raises(setup.InstallationError):
        setup.launch_installed(data_dir=None, port=0, browser=False, no_browser=False)
    spawn.assert_not_called()
    assert portable.read_bytes() == b"synthetic portable exe"


def test_launch_failure_preserves_shortcuts_and_gives_manual_fallback(folders, monkeypatch):
    portable, target, desktop, menu = folders
    setup.install_for_current_user()
    spawn = Mock(side_effect=OSError("private path"))
    monkeypatch.setattr(setup.subprocess, "Popen", spawn)
    with pytest.raises(setup.InstallationError, match="Пуск") as exc:
        setup.launch_installed(data_dir=None, port=0, browser=False, no_browser=False)
    assert spawn.call_args.args[0] == [str(target)]
    assert "private" not in str(exc.value)
    assert desktop.exists() and menu.exists() and target.read_bytes() == portable.read_bytes()

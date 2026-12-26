"""Opt-in per-user installation of the running Windows one-file executable."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import platformdirs


class InstallationError(Exception):
    """A safe, user-facing installation failure."""


def _running_executable() -> Path | None:
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return None
    return Path(sys.executable)


def _target() -> Path:
    # Keep the file name stable. The updater replaces sys.executable in place.
    return platformdirs.user_bin_path() / "lllarge" / "lllarge.exe"


def _regular_file(path: Path) -> bool:
    if path.is_symlink() or path.is_junction():
        raise InstallationError("Путь установки занят символической ссылкой или точкой соединения.")
    if not path.exists():
        return False
    if not path.is_file():
        raise InstallationError("Путь для файла приложения или ярлыка уже занят.")
    return True


def install_status() -> dict[str, bool | str | None]:
    """Report the installed executable. Missing shortcuts can be repaired separately."""
    source = _running_executable()
    unavailable = {"available": False, "installed": False, "running_installed": False, "path": None}
    if source is None:
        return unavailable
    try:
        target = _target()
        installed = _regular_file(target)
        return {
            "available": True,
            "installed": installed,
            "running_installed": installed and source.resolve() == target.resolve(),
            "path": str(target),
        }
    except (OSError, ValueError, InstallationError):
        return unavailable


# All paths are data, never interpolated into the command. Check a saved shortcut
# through a separate COM object because Save() can fail without throwing.
_SHORTCUT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$path = $env:LLLARGE_LINK
$target = $env:LLLARGE_TARGET
$directory = [IO.Path]::GetDirectoryName($target)
if ($env:LLLARGE_CREATE -eq '1') {
    $link = $shell.CreateShortcut($path)
    $link.TargetPath = $target
    $link.WorkingDirectory = $directory
    $link.IconLocation = $target + ',0'
    $link.Description = 'lllarge'
    $link.Save()
}
$check = $shell.CreateShortcut($path)
$icon = $check.IconLocation -replace ',\s*0$', ''
if ($check.TargetPath -ine $target -or $check.Arguments -or
    $check.WorkingDirectory -ine $directory -or $icon -ine $target) { exit 2 }
"""


def _shortcut(path: Path, target: Path, *, create: bool) -> None:
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    if not shell.is_absolute():
        raise InstallationError("Не удалось найти системный Windows PowerShell.")
    result = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command", _SHORTCUT_SCRIPT],
        cwd=shell.parent,
        env={
            **os.environ,
            "LLLARGE_TARGET": str(target),
            "LLLARGE_LINK": str(path),
            "LLLARGE_CREATE": "1" if create else "0",
        },
        creationflags=subprocess.CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
    )
    if not create and result.returncode == 2:
        raise InstallationError("Ярлык lllarge уже занят. Переименуйте его и повторите установку.")
    if result.returncode or not _regular_file(path):
        raise InstallationError("Windows не удалось создать или проверить ярлык lllarge.")


def _digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _stage_file(stack: ExitStack, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    folder = stack.enter_context(TemporaryDirectory(dir=dest.parent, prefix=".lllarge-"))
    return Path(folder) / dest.name


def _install(source: Path, target: Path) -> None:
    if target.parent.is_symlink() or target.parent.is_junction():
        raise InstallationError("Каталог установки lllarge занят ссылкой. Установка отменена.")
    with ExitStack() as cleanup:
        staged: list[tuple[Path, Path]] = []
        if _regular_file(target):
            if source.resolve() != target.resolve() and _digest(target) != _digest(source):
                raise InstallationError(
                    "В папке установки уже есть другой lllarge.exe. Файл сохранён без изменений. "
                    "Для обновления используйте настройки установленной версии."
                )
        else:
            copy = _stage_file(cleanup, target)
            shutil.copyfile(source, copy)
            if _digest(copy) != _digest(source):
                raise InstallationError("Не удалось проверить контрольную сумму копии lllarge.")
            staged.append((copy, target))

        # Ask Windows for the current user's desktop and Start menu, including
        # redirected folders. Never use the system-wide Programs or Startup folder.
        folders = (platformdirs.user_desktop_path(), platformdirs.user_applications_path())
        for folder in dict.fromkeys(folders):
            link = folder / "lllarge.lnk"
            if _regular_file(link):
                _shortcut(link, target, create=False)
            else:
                draft = _stage_file(cleanup, link)
                _shortcut(draft, target, create=True)
                staged.append((draft, link))

        # Same-volume rename publishes only complete files. On Windows rename
        # refuses to replace even a file created concurrently by another instance.
        for draft, dest in staged:
            draft.rename(dest)


def install_for_current_user() -> dict[str, bool | str | None]:
    """Copy once and repair missing shortcuts without moving the portable original."""
    source = _running_executable()
    if source is None:
        raise InstallationError("Установка доступна только в собранном EXE для Windows.")
    try:
        _install(source, _target())
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise InstallationError(
            "Установка не завершена. Проверьте права на запись и свободное место, затем повторите."
        ) from exc
    return install_status()


def launch_installed(*, data_dir: Path | None, port: int, browser: bool, no_browser: bool) -> None:
    """Start an independent one-file process after the portable server has shut down."""
    source = _running_executable()
    if source is None:
        raise InstallationError("Запуск установленной копии доступен только в Windows EXE.")
    try:
        target = _target()
        # Do not trust a path from the UI or a file replaced since installation.
        if (
            not target.is_absolute()
            or target.parent.is_symlink()
            or target.parent.is_junction()
            or not _regular_file(target)
            or source.resolve() == target.resolve()
            or _digest(source) != _digest(target)
        ):
            raise InstallationError("Не удалось подтвердить подлинность установленной копии.")
        args = [str(target)]
        if data_dir is not None:
            args.extend(["--data-dir", str(data_dir.resolve())])
        if port:
            args.extend(["--port", str(port)])
        if no_browser:
            args.append("--no-browser")
        elif browser:
            args.append("--browser")
        subprocess.Popen(
            args,
            cwd=target.parent,
            env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
            close_fds=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise InstallationError(
            "Windows не удалось запустить установленную копию. "
            "Попробуйте открыть lllarge через меню «Пуск»."
        ) from exc

"""File selection tests never open Explorer or use personal files."""

import ctypes
import sys
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock

import pytest

from lllarge.platform import paths


def test_missing_or_empty_path_does_not_open_a_default_folder(tmp_path, monkeypatch):
    launch = Mock()
    monkeypatch.setattr(paths, "_reveal_windows", launch)
    monkeypatch.setattr(paths.subprocess, "Popen", launch)
    for path in ("", "relative.mov", tmp_path / "missing.mov", "bad\x00path"):
        assert not paths.reveal_in_file_manager(path)
    launch.assert_not_called()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (r"D:\Папка с пробелами\a, b.MOV", r"D:\Папка с пробелами\a, b.MOV"),
        (r"\\?\D:\Мои фото\one.mov", r"D:\Мои фото\one.mov"),
        (r"\\?\UNC\server\share\Фото и видео\a.mov", r"\\server\share\Фото и видео\a.mov"),
    ],
)
def test_windows_selects_the_exact_item_and_releases_it(monkeypatch, source, expected):
    shell, ole = Mock(), Mock()
    ole.CoInitializeEx.return_value = 1  # S_FALSE also requires CoUninitialize.
    monkeypatch.setattr(ctypes, "WinDLL", {"ole32": ole, "shell32": shell}.get, raising=False)

    def parse(name, context, output, flags, attrs):
        assert name == expected
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = 123
        return 0

    shell.SHParseDisplayName.side_effect = parse
    shell.SHOpenFolderAndSelectItems.return_value = 0
    assert paths._reveal_windows(PureWindowsPath(source))
    item = shell.SHOpenFolderAndSelectItems.call_args.args[0]
    assert item.value == 123
    shell.SHOpenFolderAndSelectItems.assert_called_once_with(item, 0, None, 0)
    ole.CoTaskMemFree.assert_called_once_with(item)
    ole.CoUninitialize.assert_called_once_with()


def test_windows_parse_failure_does_not_open_explorer(monkeypatch):
    shell, ole = Mock(), Mock()
    ole.CoInitializeEx.return_value = 0
    shell.SHParseDisplayName.return_value = -1
    monkeypatch.setattr(ctypes, "WinDLL", {"ole32": ole, "shell32": shell}.get, raising=False)
    assert not paths._reveal_windows(PureWindowsPath("D:/example.mov"))
    shell.SHOpenFolderAndSelectItems.assert_not_called()
    ole.CoUninitialize.assert_called_once_with()


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Shell path round trip")
def test_windows_native_shell_resolves_file_in_worker(tmp_path: Path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    folder = tmp_path / "Архив, лето & осень"
    folder.mkdir()
    movie = folder / "День 1, 02.MOV"
    movie.write_bytes(b"synthetic")
    # Exercise the real COM and Unicode parser, intercept only the visible window.
    native = ctypes.WinDLL
    shell = native("shell32")
    shell.SHGetPathFromIDListEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_uint,
        ctypes.c_uint,
    ]
    monkeypatch.setattr(ctypes, "WinDLL", lambda dll: shell if dll == "shell32" else native(dll))
    selected = []

    def select(item, count, children, flags):
        buf = ctypes.create_unicode_buffer(32768)
        assert shell.SHGetPathFromIDListEx(item, buf, len(buf), 0)
        selected.append(Path(buf.value))
        return 0 if len(selected) == 1 else -1

    shell.SHOpenFolderAndSelectItems = Mock(side_effect=select)
    with ThreadPoolExecutor(max_workers=1) as worker:
        assert worker.submit(paths.reveal_in_file_manager, movie).result(timeout=5)
        assert not worker.submit(paths.reveal_in_file_manager, movie).result(timeout=5)
    assert selected == [movie, movie]
    assert movie.read_bytes() == b"synthetic"

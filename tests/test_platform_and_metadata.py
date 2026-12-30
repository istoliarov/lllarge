"""Tests for platform helpers, power guard, config, logging, and streaming metadata."""

from __future__ import annotations

import hashlib
import logging
import os
import unicodedata
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from lllarge.config import AppPaths, UserSettings, configure_logging, load_settings, save_settings
from lllarge.errors import RateLimitError, format_error
from lllarge.platform.paths import (
    get_free_disk_bytes,
    is_system_junk,
    normalize_filename,
    normalize_path_key,
    to_os_path,
)
from lllarge.platform.power import SleepInhibitor
from lllarge.scanner.metadata import compute_sha256_streaming, extract_media_metadata


def test_unicode_normalization_nfc_parity() -> None:
    nfd = unicodedata.normalize("NFD", "Фото_Йошкар.HEIC")
    nfc = unicodedata.normalize("NFC", "Фото_Йошкар.HEIC")
    assert nfd != nfc
    assert normalize_filename(nfd) == nfc


def test_system_junk_filter() -> None:
    assert is_system_junk(Path("Thumbs.db"))
    assert is_system_junk(Path(".DS_Store"))
    assert is_system_junk(Path("desktop.ini"))
    assert is_system_junk(Path("._IMG_0001.HEIC"))
    assert not is_system_junk(Path("IMG_0001.HEIC"))


def test_long_path_and_disk_free_bytes(tmp_path: Path) -> None:
    p = tmp_path / "a.jpg"
    p.write_bytes(b"abc")
    assert normalize_path_key(p)
    assert get_free_disk_bytes(tmp_path / "nonexistent" / "subdir") > 0

    long_candidate = tmp_path / ("x" * 120) / ("y" * 130) / "file.mov"
    os_p = to_os_path(long_candidate)
    if os.name == "nt":
        assert str(os_p).startswith("\\\\?\\")


def test_sleep_inhibitor_lifecycle() -> None:
    with SleepInhibitor(enabled=True) as guard:
        assert isinstance(guard.is_active, bool)
    assert guard.is_active is False

    disabled = SleepInhibitor(enabled=False)
    assert disabled.acquire() is False
    disabled.release()


def test_settings_and_logging_persistence(tmp_path: Path) -> None:
    paths = AppPaths(tmp_path / "cfg")
    defaults = load_settings(paths)
    assert defaults.concurrency == "auto"
    assert defaults.prevent_sleep is True

    updated = UserSettings(concurrency=2, speed_limit_mbps=12.5, prevent_sleep=False)
    save_settings(paths, updated)
    reloaded = load_settings(paths)
    assert reloaded.concurrency == 2
    assert reloaded.speed_limit_mbps == 12.5
    assert reloaded.prevent_sleep is False

    logger = logging.Logger("lllarge")
    with patch("lllarge.config.logging.getLogger", return_value=logger):
        log_file = configure_logging(paths)
    assert log_file.parent == paths.logs_dir
    (handler,) = logger.handlers
    assert isinstance(handler, RotatingFileHandler)
    try:
        assert handler.maxBytes == 5 * 1024 * 1024
        assert handler.backupCount == 2
        handler.maxBytes = 100  # Exercise the real rotation with small synthetic records.
        for i in range(4):
            logger.info("event-%d %s", i, "x" * 30)
    finally:
        handler.close()
    assert set(paths.logs_dir.iterdir()) == {
        log_file,
        paths.logs_dir / "lllarge.log.1",
        paths.logs_dir / "lllarge.log.2",
    }
    for i, suffix in enumerate(("", ".1", ".2")):
        contents = (paths.logs_dir / f"lllarge.log{suffix}").read_text(encoding="utf-8")
        assert f"event-{3 - i}" in contents
        assert "event-0" not in contents


def test_streaming_sha256_and_metadata_extraction(tmp_path: Path) -> None:
    cid = "A1B2C3D4-1111-2222-3333-444455556666"
    mov = tmp_path / "2024_02_20_14_30_IMG_1000.MOV"
    payload = (
        b"ftypqt  "
        + (b"0" * (300 * 1024))
        + b"com.apple.quicktime.content.identifier"
        + cid.encode("ascii")
        + b"still-image-time"
    )
    mov.write_bytes(payload)

    expected_hash = hashlib.sha256(payload).hexdigest()
    assert compute_sha256_streaming(mov, chunk_size=32 * 1024) == expected_hash
    meta = extract_media_metadata(mov)
    assert meta.content_identifier == cid
    assert meta.has_still_image_time is True
    assert meta.captured_at == "2024-02-20T14:30:00Z"

    heic = tmp_path / "IMG_2000.HEIC"
    heic.write_bytes(
        b"ftypheicExif\x00\x002022:11:05 09:15:42\x00ContentIdentifier:" + cid.encode()
    )
    hmeta = extract_media_metadata(heic)
    assert hmeta.captured_at == "2022-11-05T09:15:42Z"
    assert hmeta.content_identifier == cid


def test_error_formatter_human_and_technical() -> None:
    fe = format_error(RateLimitError("Too many requests", retry_after=15, http_status=429))
    assert fe.error_class == "rate_limit"
    assert "429" in fe.technical_detail
    assert "ограничил" in fe.user_message

    fe_nf = format_error(FileNotFoundError("missing.jpg"))
    assert fe_nf.code == "FileNotFoundError"
    fe_perm = format_error(PermissionError("denied"))
    assert fe_perm.code == "PermissionError"
    fe_other = format_error(RuntimeError("boom"))
    assert fe_other.code == "RuntimeError"


def test_cli_free_port() -> None:
    from lllarge.cli import (
        _build_uvicorn_config,
        _pick_free_port,
        _resolve_window_bg,
        _resolve_window_icon,
    )
    from lllarge.platform.paths import detect_system_dark_mode, enable_windows_dpi_awareness

    port = _pick_free_port()
    assert 1024 <= port <= 65535
    assert isinstance(enable_windows_dpi_awareness(), bool)
    assert isinstance(detect_system_dark_mode(), bool)
    assert _resolve_window_bg("dark") == "#131314"
    assert _resolve_window_bg("light") == "#F8FAFD"
    assert _resolve_window_bg("system") in ("#131314", "#F8FAFD")
    win_icon = _resolve_window_icon("win32")
    assert win_icon is not None and win_icon.lower().endswith(".ico")
    assert Path(win_icon).exists()
    linux_icon = _resolve_window_icon("linux")
    assert linux_icon is not None and linux_icon.lower().endswith(".png")
    cfg = _build_uvicorn_config(app=None, host="127.0.0.1", port=port)
    assert cfg.port == port


def test_native_window_failure_keeps_browser_fallback_alive(monkeypatch):
    import sys
    from types import SimpleNamespace

    from lllarge.cli import _run_native_window

    def unavailable(**kwargs):
        raise RuntimeError("No WebView")

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(create_window=unavailable))
    server = SimpleNamespace(should_exit=False)
    assert not _run_native_window("http://127.0.0.1", server)
    assert not server.should_exit

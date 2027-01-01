"""Shared pytest fixtures mirroring a real iPhone media archive."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from lllarge.config import AppPaths
from lllarge.db.store import StateStore
from lllarge.i18n import render_ui
from lllarge.web.templates import STATIC_DIR, ui_template


@pytest.fixture
def confirm_removal(monkeypatch):
    """Drive both steps without spending wall time in integration tests."""
    ticks = 0.0
    monkeypatch.setattr("lllarge.web.routes.jobs.monotonic", lambda: ticks)

    def remove(client, url):
        nonlocal ticks
        first = client.post(url + "/close/prepare", json={"word": "DELETE"})
        first.raise_for_status()
        ticks += 5
        return client.post(url + "/close", json=first.json())

    return remove


@pytest.fixture(autouse=True)
def offline_tests(monkeypatch):
    """A missing fake must never fall back to a live service or OS credentials."""

    def reject(*args, **kwargs):
        pytest.fail("Unexpected real network or credential access in an offline test")

    original_connect = socket.socket.connect
    monkeypatch.setattr("lllarge.i18n._system_locale", lambda: "ru_RU")

    def loopback_only(sock, address):
        # Windows asyncio creates a socketpair on loopback for its wake-up pipe.
        if not isinstance(address, tuple) or address[0] not in ("127.0.0.1", "::1"):
            reject()
        return original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    monkeypatch.setattr(socket, "getaddrinfo", reject)
    monkeypatch.setattr("keyring.get_password", reject)
    monkeypatch.setattr("keyring.set_password", reject)
    monkeypatch.setattr("keyring.delete_password", reject)


@pytest.fixture
def ru_ui(tmp_path: Path) -> Path:
    for script in (STATIC_DIR / "scripts").glob("*.js"):
        (tmp_path / script.name).write_text(render_ui(script.read_text("utf-8"), "ru-RU"), "utf-8")
    path = tmp_path / "index.html"
    path.write_text(render_ui(ui_template(), "ru-RU"), encoding="utf-8")
    return path


@pytest.fixture
def app_paths(tmp_path: Path) -> AppPaths:
    return AppPaths(tmp_path / "appdata").ensure()


@pytest.fixture
def store(app_paths: AppPaths) -> StateStore:
    st = StateStore(app_paths.db_path)
    yield st
    st.close()


@pytest.fixture
def sample_iphone_archive(tmp_path: Path) -> Path:
    """
    Create a realistic synthetic iPhone export folder structure:
      - Camera Roll: 1 Live Photo pair (HEIC+MOV with Apple ContentIdentifier & EXIF),
                     1 standalone MOV, 1 standalone JPG, plus Thumbs.db junk
      - Live Photos: exact duplicate of the Live Photo pair
      - Videos:      exact duplicate of the standalone MOV
      - Portrait:    1 unique HEIC NOT present in Camera Roll
    """
    root = tmp_path / "iphone_archive"
    cr = root / "Camera Roll"
    lp = root / "Live Photos"
    vid = root / "Videos"
    port = root / "Portrait"
    for d in (cr, lp, vid, port):
        d.mkdir(parents=True)

    cid = b"12345678-1234-5678-1234-56789ABCDEF0"
    heic_payload = (
        b"ftypheicExif\x00\x002024:01:15 10:00:15\x00ContentIdentifier:" + cid + b"X" * 2048
    )
    live_mov_payload = (
        b"ftypqt  com.apple.quicktime.content.identifier\x00"
        + cid
        + b"still-image-time"
        + b"M" * 4096
    )
    big_video_payload = b"ftypqt  " + (b"V" * (180 * 1024))  # 180 KB multi-chunk video
    jpg_payload = b"\xff\xd8\xff\xe1Exif\x00\x002024:03:10 09:15:00" + b"J" * 1024
    portrait_unique = b"ftypheicExif\x00\x002024:04:01 12:00:00" + b"P" * 1500

    # Camera Roll
    (cr / "2024_01_15_10_00_IMG_0001.HEIC").write_bytes(heic_payload)
    (cr / "2024_01_15_10_00_IMG_0001.MOV").write_bytes(live_mov_payload)
    (cr / "2024_02_20_14_30_IMG_0002.MOV").write_bytes(big_video_payload)
    (cr / "2024_03_10_09_15_IMG_0003.JPG").write_bytes(jpg_payload)
    (cr / "Thumbs.db").write_bytes(b"junk")
    (cr / ".DS_Store").write_bytes(b"junk")

    # Cross-folder duplicates (typical for iPhone smart-folder exports)
    (lp / "2024_01_15_10_00_IMG_0001.HEIC").write_bytes(heic_payload)
    (lp / "2024_01_15_10_00_IMG_0001.MOV").write_bytes(live_mov_payload)
    (vid / "2024_02_20_14_30_IMG_0002.MOV").write_bytes(big_video_payload)

    # Unique file outside Camera Roll
    (port / "2024_04_01_12_00_IMG_0004.HEIC").write_bytes(portrait_unique)

    return root

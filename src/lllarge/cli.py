"""CLI and native desktop window launcher for lllarge."""

from __future__ import annotations

import argparse
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn

from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths, configure_logging
from lllarge.web.app import create_app


def _pick_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _open_desktop_window(url: str) -> None:
    """Open URL in native frameless Edge/Chrome app window on Windows/macOS, or default browser."""
    if sys.platform == "win32":
        for exe in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        ):
            if Path(exe).exists():
                subprocess.Popen([exe, f"--app={url}"])
                return
    elif sys.platform == "darwin":
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if chrome.exists():
            subprocess.Popen([str(chrome), f"--app={url}"])
            return
    elif shutil.which("chromium") or shutil.which("google-chrome"):
        exe = shutil.which("google-chrome") or shutil.which("chromium")
        assert exe is not None
        subprocess.Popen([exe, f"--app={url}"])
        return
    webbrowser.open(url)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lllarge",
        description="Надёжная утилита переноса больших медиаархивов с iCloud Photos",
    )
    parser.add_argument("--port", type=int, default=0, help="Порт на 127.0.0.1 (0 = авто)")
    parser.add_argument("--no-browser", action="store_true", help="Не открывать окно автоматически")
    parser.add_argument("--mock", action="store_true", help="Запуск с локальным mock-бэкендом")
    parser.add_argument("--data-dir", type=Path, default=None, help="Каталог хранения state.sqlite")
    args = parser.parse_args(argv)

    paths = AppPaths(args.data_dir).ensure()
    configure_logging(paths)

    backend = (
        MockFaultInjectionBackend(authenticated=True)
        if args.mock
        else ICloudPhotosBackend(paths.sessions_dir)
    )
    app = create_app(paths=paths, backend=backend)

    port = args.port or _pick_free_port("127.0.0.1")
    url = f"http://127.0.0.1:{port}"
    print("=" * 56)
    print(f"  lllarge — iCloud Photos Transfer ({url})")
    print(f"  Данные и БД: {paths.root}")
    print("  Окно приложения откроется автоматически.")
    print("  Не закрывайте это окно во время работы (выход: Ctrl+C).")
    print("=" * 56, flush=True)

    if not args.no_browser:
        def _launch() -> None:
            time.sleep(0.7)
            _open_desktop_window(url)

        threading.Thread(target=_launch, daemon=True).start()

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

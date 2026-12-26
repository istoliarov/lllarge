"""CLI and console-free native desktop window launcher for lllarge."""

from __future__ import annotations

import argparse
import logging
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn

from lllarge import __version__
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths, configure_logging, load_settings
from lllarge.platform.paths import detect_system_dark_mode, enable_windows_dpi_awareness
from lllarge.web.app import STATIC_DIR, create_app

logger = logging.getLogger("lllarge.cli")


def _pick_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _wait_for_port(host: str, port: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.2)
            if s.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.05)
    return False


def _open_browser_fallback(url: str) -> None:
    """Fallback if native WebView2/WKWebView is unavailable."""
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
    elif shutil.which("google-chrome") or shutil.which("chromium"):
        exe = shutil.which("google-chrome") or shutil.which("chromium")
        assert exe is not None
        subprocess.Popen([exe, f"--app={url}"])
        return
    webbrowser.open(url)


def _resolve_window_bg(theme: str) -> str:
    """Match initial native window background to Light/Dark/Auto theme to avoid flash."""
    if theme == "dark":
        return "#131314"
    if theme == "light":
        return "#F8FAFD"
    return "#131314" if detect_system_dark_mode() else "#F8FAFD"


def _resolve_window_icon(platform_name: str | None = None) -> str | None:
    """Return a platform-compatible window icon path for pywebview.

    On Windows, pywebview's WinForms backend passes the path directly to
    ``System.Drawing.Icon(path)``, which only accepts ``.ico`` files (passing a
    ``.png`` crashes the .NET STA thread with ``System.ArgumentException``).
    Returning ``None`` on Windows lets pywebview fall back to the icon embedded
    in the ``.exe``.
    """
    plat = platform_name or sys.platform
    if plat == "win32":
        ico_file = STATIC_DIR / "icon.ico"
        return str(ico_file) if ico_file.exists() else None
    png_file = STATIC_DIR / "icon.png"
    return str(png_file) if png_file.exists() else None


def _close_splash() -> None:
    """Close PyInstaller's native boot splash screen if running from a frozen build."""
    try:
        import pyi_splash  # type: ignore[import-not-found]

        if pyi_splash.is_alive():
            pyi_splash.close()
    except Exception:
        pass


def _run_native_window(url: str, server: uvicorn.Server, *, bg_color: str = "#F8FAFD") -> bool:
    """Open a native OS desktop window (WebView2 on Windows / WKWebView on macOS)."""
    try:
        import webview  # type: ignore[import-untyped]
    except Exception as exc:
        logger.warning("pywebview unavailable, falling back to browser: %s", exc)
        _close_splash()
        return False

    try:
        win = webview.create_window(
            title=f"lllarge {__version__} — iCloud Photos",
            url=url,
            width=1280,
            height=840,
            min_size=(380, 560),
            resizable=True,
            background_color=bg_color,
        )
        if win is not None:
            win.events.loaded += _close_splash
            win.events.shown += _close_splash
        icon_path = _resolve_window_icon()
        logger.info("Opening native WebView window (icon=%s)", icon_path or "embedded")
        webview.start(icon=icon_path)
        server.should_exit = True
        return True
    except Exception as exc:
        logger.warning("Native WebView failed to start, falling back to browser: %s", exc)
        return False
    finally:
        _close_splash()


def _build_uvicorn_config(app, host: str, port: int) -> uvicorn.Config:
    """Create a uvicorn Config safe for PyInstaller --windowed builds (where stdout is None)."""
    kwargs: dict[str, object] = {
        "host": host,
        "port": port,
        "log_level": "warning",
        "access_log": False,
    }
    if sys.stdout is None or sys.stderr is None:
        kwargs["log_config"] = None
    return uvicorn.Config(app, **kwargs)  # type: ignore[arg-type]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lllarge",
        description="Надёжная утилита переноса больших медиаархивов с iCloud Photos",
    )
    parser.add_argument("--port", type=int, default=0, help="Порт на 127.0.0.1 (0 = авто)")
    parser.add_argument(
        "--no-browser", action="store_true", help="Запустить только локальный сервер"
    )
    parser.add_argument("--browser", action="store_true", help="Открыть в браузере вместо окна")
    parser.add_argument("--mock", action="store_true", help="Запуск с локальным mock-бэкендом")
    parser.add_argument("--data-dir", type=Path, default=None, help="Каталог хранения state.sqlite")
    args = parser.parse_args(argv)

    enable_windows_dpi_awareness()
    paths = AppPaths(args.data_dir)
    if args.mock:
        paths = AppPaths(paths.root / "mock")
    paths.ensure()
    configure_logging(paths)

    backend = (
        MockFaultInjectionBackend(authenticated=True)
        if args.mock
        else ICloudPhotosBackend(paths.sessions_dir)
    )

    server_ref: list[uvicorn.Server] = []

    def _request_clean_exit() -> None:
        if server_ref:
            server_ref[0].should_exit = True
        try:
            import webview  # type: ignore[import-untyped]

            for win in list(getattr(webview, "windows", []) or []):
                win.destroy()
        except Exception:
            pass

    app = create_app(
        paths=paths,
        backend=backend,
        auto_check_on_startup=not args.no_browser and not args.mock,
        on_request_exit=_request_clean_exit,
    )

    host = "127.0.0.1"
    port = args.port or _pick_free_port(host)
    url = f"http://{host}:{port}"
    logger.info("Starting lllarge %s on %s (data=%s)", __version__, url, paths.root)

    config = _build_uvicorn_config(app, host, port)
    server = uvicorn.Server(config)
    server_ref.append(server)

    if args.no_browser:
        _close_splash()
        if sys.stdout is not None:
            print(f"lllarge {__version__}: {url} (data: {paths.root})", flush=True)
        server.run()
        return 0

    server_thread = threading.Thread(target=server.run, name="lllarge-server", daemon=True)
    server_thread.start()

    if not _wait_for_port(host, port, timeout=15.0):
        logger.error("Local server failed to bind on %s", url)
        _close_splash()
        server.should_exit = True
        return 1

    if not args.browser:
        user_settings = load_settings(paths)
        bg_color = _resolve_window_bg(user_settings.theme)
        opened = _run_native_window(url, server, bg_color=bg_color)
        if opened:
            server_thread.join(timeout=5.0)
            return 0

    # Browser fallback mode (keep server alive until terminated)
    _close_splash()
    _open_browser_fallback(url)
    try:
        while server_thread.is_alive():
            server_thread.join(timeout=0.5)
    except KeyboardInterrupt:
        server.should_exit = True
        server_thread.join(timeout=5.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

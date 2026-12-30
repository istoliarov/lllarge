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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import uvicorn

from lllarge import __version__
from lllarge.backends.icloud_photos import ICloudPhotosBackend
from lllarge.backends.mock import MockFaultInjectionBackend
from lllarge.config import AppPaths, configure_logging, load_settings
from lllarge.i18n import detect_language, tr, use_language
from lllarge.platform import installation, tray, windows_update
from lllarge.platform.paths import detect_system_dark_mode, enable_windows_dpi_awareness
from lllarge.web.app import STATIC_DIR, create_app

logger = logging.getLogger("lllarge.cli")


def _pick_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _wait_for_server(server: uvicorn.Server, thread: threading.Thread, timeout: float) -> bool:
    """Only accept our own socket binding, even when another app has our port."""
    deadline = time.monotonic() + timeout
    while thread.is_alive() and time.monotonic() < deadline:
        if server.started:
            return True
        thread.join(timeout=0.05)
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
    if not webbrowser.open(url):
        raise OSError("No browser available")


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


def _active_splash() -> Any:
    try:
        import pyi_splash  # type: ignore[import-not-found]

        return pyi_splash if pyi_splash.is_alive() else None
    except ImportError:
        return None


def _close_splash() -> None:
    try:
        if splash := _active_splash():
            splash.close()
    except Exception:
        logger.debug("Splash already closed", exc_info=True)


def _finish_splash(splash: Any) -> None:
    """Wait for the bootloader to paint and hold the last frame, off the UI thread."""
    try:
        splash.update_text("lllarge-ready")
        # PyInstaller has a send-only public API. The build's Tcl extension replies
        # on the same channel. Never strand a hidden window if the parent exits.
        channel = splash._ipc_socket
        previous = channel.gettimeout()
        try:
            channel.settimeout(1.5)
            if channel.recv(1) != b"1":
                raise ConnectionError("Splash closed before the last frame")
        finally:
            channel.settimeout(previous)
        logger.info("Startup animation completed")
    except (AttributeError, OSError, RuntimeError) as exc:
        logger.warning("Splash did not confirm completion: %s", type(exc).__name__)


def _reveal_window(window: Any, splash: Any, on_ready: Callable[[], None] | None = None) -> None:
    """pywebview runs this function once in a worker while the GUI loop is active."""
    loaded = window.events.loaded.wait(timeout=12)
    if not loaded:
        logger.warning("WebView load timed out, revealing window")
    if window.events.closed.is_set():
        return
    try:
        _finish_splash(splash)
        if not window.events.closed.is_set():
            window.show()
            if on_ready:
                # A loading timeout reveals the window, but a blank WebView
                # must not confirm startup and discard the previous EXE.
                if not loaded:
                    window.events.loaded += on_ready
                if loaded or window.events.loaded.is_set():
                    on_ready()
    finally:
        _close_splash()


def _run_native_window(
    url: str,
    server: uvicorn.Server,
    *,
    bg_color: str = "#F8FAFD",
    on_ready: Callable[[], None] | None = None,
    app_state: Any = None,
) -> bool:
    """Open a native OS desktop window (WebView2 on Windows / WKWebView on macOS)."""
    try:
        import webview  # type: ignore[import-untyped]
    except Exception as exc:
        logger.warning("pywebview unavailable, falling back to browser: %s", exc)
        return False

    try:
        splash = _active_splash()
        win = webview.create_window(
            title=f"lllarge {__version__} — iCloud Photos",
            url=url + "/#native-splash" if splash else url,
            hidden=bool(splash),
            width=1280,
            height=840,
            min_size=(380, 560),
            resizable=True,
            background_color=bg_color,
        )
        if win is None:
            return False
        if sys.platform == "win32" and app_state is not None:
            tray.attach(win, app_state)
        icon_path = _resolve_window_icon()
        logger.info("Opening native WebView window (icon=%s)", icon_path or "embedded")
        if splash:
            webview.start(_reveal_window, (win, splash, on_ready), icon=icon_path)
        else:
            if on_ready:
                win.events.loaded += on_ready
            webview.start(icon=icon_path)
        _close_splash()
        server.should_exit = True
        return True
    except Exception as exc:
        logger.warning("Native WebView failed to start, falling back to browser: %s", exc)
        return False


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


def _finish_run(app: Any, args: argparse.Namespace) -> int:
    settings = getattr(app.state.ctx, "settings", None)
    with use_language(getattr(settings, "language", "ru-RU")):
        return _finish_localized(app, args)


def _finish_localized(app: Any, args: argparse.Namespace) -> int:
    """Never start a second owner of the database while the first one is closing."""
    ctx = app.state.ctx
    if (
        ctx.shutdown_complete and getattr(ctx, "pending_update", None) is not None
        and ctx.updater.last_info.install_on_exit
    ):
        try:
            if ctx.updater.launch_self_replace(ctx.pending_update, restart=False):
                return 0
        except Exception:
            logger.error("Could not schedule the deferred update")
        if sys.platform == "win32" and not args.no_browser:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                0, tr("msg.update_failed"),
                "lllarge", 0x30,
            )
        return 1
    if not ctx.restart_after_install:
        return 0
    try:
        if not ctx.shutdown_complete:
            raise installation.InstallationError(
                tr("msg.abnormal_exit")
            )
        installation.launch_installed(
            data_dir=ctx.paths.root if args.data_dir else None,
            port=args.port,
            browser=args.browser,
            no_browser=args.no_browser,
        )
    except installation.InstallationError as exc:
        logger.error("Installed application did not start: %s", exc)
        if sys.platform == "win32" and not args.no_browser:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, str(exc), tr("msg.launch_title"), 0x30)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if "--help" in arguments or "-h" in arguments:
        with use_language(detect_language()):
            return _main(arguments)
    return _main(arguments)


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="lllarge",
        description=tr("cli.description"),
    )
    parser.add_argument("--port", type=int, default=0, help=tr("cli.port"))
    parser.add_argument(
        "--no-browser", action="store_true", help=tr("cli.server")
    )
    parser.add_argument("--browser", action="store_true", help=tr("cli.browser"))
    parser.add_argument("--mock", action="store_true", help=tr("cli.mock"))
    parser.add_argument("--data-dir", type=Path, default=None, help=tr("cli.data_dir"))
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
    window_ready = threading.Event()

    def _mark_ready() -> None:
        if not window_ready.is_set():
            windows_update.notify_update_ready()
            window_ready.set()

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
        window_ready=window_ready,
    )

    host = "127.0.0.1"
    port = args.port or _pick_free_port(host)
    url = f"http://{host}:{port}"
    logger.info("Starting lllarge %s on %s (data=%s)", __version__, url, paths.root)

    config = _build_uvicorn_config(app, host, port)
    server = uvicorn.Server(config)
    server_ref.append(server)

    if args.no_browser:
        # Uvicorn's first tick follows successful startup and socket binding.
        async def _server_ready() -> None:
            config.callback_notify = None
            _mark_ready()

        config.callback_notify = _server_ready
        _close_splash()
        if sys.stdout is not None:
            print(f"lllarge {__version__}: {url} (data: {paths.root})", flush=True)
        server.run()
        return _finish_run(app, args)

    server_thread = threading.Thread(target=server.run, name="lllarge-server", daemon=True)
    server_thread.start()

    if not _wait_for_server(server, server_thread, timeout=15.0):
        logger.error("Local server failed to bind on %s", url)
        _close_splash()
        server.should_exit = True
        return 1

    if not args.browser:
        user_settings = load_settings(paths)
        bg_color = _resolve_window_bg(user_settings.theme)
        opened = _run_native_window(
            url, server, bg_color=bg_color, on_ready=_mark_ready, app_state=app.state
        )
        if opened:
            server_thread.join()
            return _finish_run(app, args)

    # Browser fallback mode (keep server alive until terminated)
    if splash := _active_splash():
        _finish_splash(splash)
        _close_splash()
        url += "/#native-splash"
    try:
        _open_browser_fallback(url)
    except OSError:
        logger.error("Could not open browser")
        server.should_exit = True
        server_thread.join(timeout=5)
        return 1
    _mark_ready()
    try:
        while server_thread.is_alive():
            server_thread.join(timeout=0.5)
    except KeyboardInterrupt:
        server.should_exit = True
        server_thread.join(timeout=5.0)
    return _finish_run(app, args)


if __name__ == "__main__":
    raise SystemExit(main())

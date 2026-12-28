"""Allow running via `python -m lllarge` and PyInstaller --windowed builds."""

from __future__ import annotations

import logging
import os
import sys
import traceback


def _ensure_std_streams() -> None:
    """Guard against sys.stdout/stderr being None in Windows --windowed builds."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def _show_fatal_error(message: str) -> None:
    try:
        import pyi_splash  # type: ignore[import-not-found]

        if pyi_splash.is_alive():
            pyi_splash.close()
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, "lllarge — Ошибка запуска", 0x10)
        except Exception:
            pass


_ensure_std_streams()

if __name__ == "__main__":
    try:
        from lllarge.cli import main

        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        logging.getLogger("lllarge.cli").exception("Unhandled fatal startup error")
        if "--mock" not in sys.argv or "--no-browser" not in sys.argv:
            _show_fatal_error(f"Не удалось запустить lllarge:\n\n{exc}\n\n{traceback.format_exc()}")
        raise SystemExit(1) from exc

"""Cross-platform anti-sleep guard (Windows SetThreadExecutionState / macOS caffeinate)."""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys

logger = logging.getLogger("lllarge.power")

# Windows SetThreadExecutionState flags
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


class SleepInhibitor:
    """Prevents OS idle sleep during long multi-hour transfers."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._active = False
        self._proc: subprocess.Popen[bytes] | None = None

    @property
    def is_active(self) -> bool:
        return self._active

    def acquire(self) -> bool:
        if not self.enabled or self._active:
            return self._active
        try:
            if sys.platform == "win32":
                kernel32 = getattr(ctypes, "windll", None)
                if kernel32 is not None:
                    res = kernel32.kernel32.SetThreadExecutionState(
                        _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED
                    )
                    self._active = bool(res)
            elif sys.platform == "darwin":
                self._proc = subprocess.Popen(
                    ["caffeinate", "-i"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._active = True
            else:
                self._active = True
        except Exception as exc:
            logger.warning("Could not acquire anti-sleep guard: %s", exc)
            self._active = False
        return self._active

    def release(self) -> None:
        if not self._active:
            return
        try:
            if sys.platform == "win32":
                kernel32 = getattr(ctypes, "windll", None)
                if kernel32 is not None:
                    kernel32.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
            elif self._proc is not None:
                self._proc.terminate()
                self._proc.wait(timeout=2)
                self._proc = None
        except Exception as exc:
            logger.warning("Error releasing anti-sleep guard: %s", exc)
        finally:
            self._active = False

    def __enter__(self) -> SleepInhibitor:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()

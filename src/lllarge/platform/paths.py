"""Cross-platform path normalization, Windows long paths, disk checks, and OS reveal."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

SYSTEM_JUNK_NAMES = frozenset(
    {
        "thumbs.db",
        "desktop.ini",
        ".ds_store",
        ".spotlight-v100",
        ".trashes",
        "ehthumbs.db",
    }
)


def normalize_path_key(path: Path | str) -> str:
    """Return NFC-normalized canonical path string for cross-OS consistency."""
    raw = str(Path(path).resolve())
    nfc = unicodedata.normalize("NFC", raw)
    if os.name == "nt":
        return nfc.lower()
    return nfc


def normalize_filename(name: str) -> str:
    """Normalize filename to Unicode NFC so Windows and macOS match identically."""
    return unicodedata.normalize("NFC", name)


def download_filename(name: str) -> str:
    """Map an untrusted cloud name to a single portable filename."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", normalize_filename(name)).rstrip(" .")
    if not name:
        return "download"
    if re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[0-9¹²³]", name.split(".")[0].rstrip(), re.I):
        name = "_" + name
    return name


def to_os_path(path: Path | str) -> Path:
    """Wrap long Windows paths (>240 chars) with \\\\?\\ prefix for safe I/O."""
    p = Path(path)
    if os.name != "nt":
        return p
    resolved = str(p.resolve())
    if resolved.startswith("\\\\?\\"):
        return Path(resolved)
    if len(resolved) >= 240:
        if resolved.startswith("\\\\"):
            return Path("\\\\?\\UNC\\" + resolved.lstrip("\\"))
        return Path("\\\\?\\" + resolved)
    return Path(resolved)


def is_system_junk(path: Path) -> bool:
    """Return True for OS metadata files that should never be uploaded."""
    name = path.name.lower()
    if name in SYSTEM_JUNK_NAMES:
        return True
    if name.startswith("._"):  # macOS AppleDouble resource forks
        return True
    return False


def get_free_disk_bytes(target_path: Path | str) -> int:
    """Return available bytes on the filesystem containing target_path."""
    p = Path(target_path).resolve()
    while not p.exists() and p != p.parent:
        p = p.parent
    usage = shutil.disk_usage(p)
    return int(usage.free)


def enable_windows_dpi_awareness() -> bool:
    """Enable Per-Monitor DPI Awareness v2 on Windows for crisp rendering on 4K displays."""
    if sys.platform != "win32":
        return False
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        res = windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        if res:
            return True
    except Exception:
        pass
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            # PROCESS_PER_MONITOR_DPI_AWARE = 2
            windll.shcore.SetProcessDpiAwareness(2)
            return True
    except Exception:
        pass
    return False


def detect_system_dark_mode() -> bool:
    """Detect whether OS prefers Dark Mode (Windows registry / macOS defaults)."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return int(val) == 0
        except Exception:
            return False
    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            return res.returncode == 0 and "dark" in res.stdout.lower()
        except Exception:
            return False
    return False


def reveal_in_file_manager(path: Path | str) -> bool:
    """Highlight file in Windows Explorer or macOS Finder."""
    p = Path(path).resolve()
    if not p.exists():
        return False
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{p}"])
            return True
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)])
            return True
        subprocess.Popen(["xdg-open", str(p.parent)])
        return True
    except OSError:
        return False

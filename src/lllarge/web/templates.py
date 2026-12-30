"""Assemble trusted, packaged UI fragments before localization and per-request injection."""

import re
import sys
from functools import cache
from pathlib import Path


def _resolve_static_dir() -> Path:
    root = getattr(sys, "_MEIPASS", None)
    if root:
        candidate = Path(root) / "lllarge" / "web" / "static"
        if candidate.exists():
            return candidate
    return Path(__file__).parent / "static"


STATIC_DIR = _resolve_static_dir()
_INCLUDE = re.compile(r"<!-- include ((?:scripts|styles|panels)/[a-z-]+\.(?:js|css|html)) -->")


@cache
def ui_template() -> str:
    """Keep a single script nonce and avoid serving unlocalized JavaScript."""
    shell = (STATIC_DIR / "index.html").read_text("utf-8")
    return _INCLUDE.sub(lambda m: (STATIC_DIR / m[1]).read_text("utf-8"), shell)

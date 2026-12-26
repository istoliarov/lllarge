"""Allow running via `python -m lllarge` and PyInstaller --windowed builds."""

from __future__ import annotations

import os
import sys


def _ensure_std_streams() -> None:
    """Guard against sys.stdout/stderr being None in Windows --windowed builds."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


_ensure_std_streams()

from lllarge.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())

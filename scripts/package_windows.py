"""Extend the one-file bootloader's splash before PyInstaller generates the spec."""

from pathlib import Path

from PyInstaller.__main__ import run
from PyInstaller.building import splash_templates


def main() -> None:
    # The splash runs in the parent process, before Python or WebView2 is available.
    # Only extend the in-memory template for this build. Fail on incompatible IPC changes.
    if (
        "proc _ipc_caller {channel client_name}" not in splash_templates.ipc_script
        or "global status_text" not in splash_templates.ipc_script
        or "canvas .root.canvas" not in splash_templates.splash_canvas_setup
    ):
        raise RuntimeError("Check the PyInstaller splash interface before upgrading")
    progress = Path(__file__).with_name("splash_progress.tcl").read_text(encoding="utf-8")
    splash_templates.raise_window += "\n" + progress
    run()


if __name__ == "__main__":
    main()

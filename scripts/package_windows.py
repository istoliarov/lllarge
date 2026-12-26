"""Extend the one-file bootloader's splash before PyInstaller generates the spec."""

import sys
from pathlib import Path


def splash_script(regions: str) -> str:
    layout = Path(__file__).with_name("splash_layout.tcl").read_text(encoding="utf-8")
    progress = Path(__file__).with_name("splash_progress.tcl").read_text(encoding="utf-8")
    # PyInstaller stores the character count as the byte length. Use Tcl escapes
    # in double-quoted labels so UTF-8 text cannot truncate the boot script.
    script = f"set logo_regions {{{regions}}}\n{layout}\n{progress}"
    return script.encode("ascii", "backslashreplace").decode("ascii")


def main() -> None:
    from PyInstaller.__main__ import run
    from PyInstaller.building import splash_templates

    # The splash runs in the parent process, before Python or WebView2 is available.
    # Only extend the in-memory template for this build. Fail on incompatible IPC changes.
    if (
        "proc _ipc_caller {channel client_name}" not in splash_templates.ipc_script
        or "global status_text" not in splash_templates.ipc_script
        or "image create photo splash_image" not in splash_templates.image_script
        or "pack .root" not in splash_templates.pack_widgets
    ):
        raise RuntimeError("Check the PyInstaller splash interface before upgrading")
    # Draw directly at the monitor DPI before Tk maps the window. Keep the
    # bootloader's IPC, image loading and window management intact.
    sheet = sys.argv[sys.argv.index("--splash") + 1]
    regions = Path(sheet + ".regions").read_text(encoding="ascii")
    splash_templates.splash_canvas_setup = splash_script(regions)
    splash_templates.transparent_setup = ""
    run()


if __name__ == "__main__":
    main()

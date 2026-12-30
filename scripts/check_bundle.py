"""Verify the frozen import table without invoking the executable."""

import sys

REQUIRED = {
    "lllarge.backends.ipd_auth",
    "lllarge.backends.photos_api",
    "pyicloud_ipd.base",
    "keyring",
    "httpx2",
    "webview.platforms.edgechromium",
}
EXCLUDED = {"pyicloud", "httpx", "keyrings", "pytest", "_pytest", "PyInstaller"}


def verify(modules: set[str]) -> None:
    missing = REQUIRED - modules
    unexpected = EXCLUDED & {name.partition(".")[0] for name in modules}
    if missing or unexpected:
        raise ValueError(f"Missing {sorted(missing)}, unexpected {sorted(unexpected)}")


if __name__ == "__main__":
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(sys.argv[1])
    if "LICENSE" not in archive.toc:
        raise ValueError("Missing lllarge license in the Windows bundle")
    modules = archive.open_embedded_archive("PYZ.pyz")
    verify(set(modules.toc))
    print("Windows bundle dependency check passed")

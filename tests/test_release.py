"""Release gates using only source metadata and synthetic bytes."""

import hashlib
import tomllib
from pathlib import Path

import pytest

from lllarge import __version__
from scripts.release import ROOT, check_version, release_notes


def test_project_version_and_changelog_agree(tmp_path: Path):
    with (ROOT / "pyproject.toml").open("rb") as metadata:
        project = tomllib.load(metadata)["project"]["version"]
    check_version(project, __version__, f"v{project}")
    _fake_assets(tmp_path, project)
    notes = release_notes(project, (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), tmp_path)
    assert notes.startswith("### English") and "### Русский" in notes
    assert "Download and run" in notes
    assert "[Unreleased]" not in notes and f"lllarge-v{project}-windows-x64.exe" in notes


@pytest.mark.parametrize("tag", ["v0.3.1", "0.4.0", "v0.4.0-rc.1", "v0.4.0+dev", "v0.4.0 "])
def test_release_rejects_wrong_tag(tag):
    with pytest.raises(ValueError):
        check_version("0.4.0", "0.4.0", tag)


def test_release_rejects_mislabelled_build():
    with pytest.raises(ValueError):
        check_version("0.4.0", "0.3.2", None)
    with pytest.raises(ValueError):
        check_version("0.04.0", "0.04.0", "v0.04.0")


def _fake_assets(dist: Path, version: str) -> str:
    name = f"lllarge-v{version}-windows-x64.exe"
    data = b"test fixture, not an executable"
    digest = hashlib.sha256(data).hexdigest()
    (dist / name).write_bytes(data)
    (dist / "SHA256SUMS.txt").write_text(f"{digest}  {name}\n", encoding="ascii")
    return digest


def test_notes_include_only_current_section_and_verified_digest(tmp_path: Path):
    digest = _fake_assets(tmp_path, "1.2.0")
    changelog = (
        "## [Unreleased]\nFuture\n## [1.2.0] - 2026-01-02\n### Fixed\nCurrent\n"
        "## [1.1.0] - 2026-01-01\nOld\n"
    )
    notes = release_notes("1.2.0", changelog, tmp_path)
    assert "Current" in notes and digest in notes and "--mock" in notes
    assert "Future" not in notes and "Old" not in notes
    for invalid in ("", changelog + changelog, "## [1.2.0] - 2026-01-02\n"):
        with pytest.raises(ValueError, match="changelog"):
            release_notes("1.2.0", invalid, tmp_path)

    manifest = tmp_path / "SHA256SUMS.txt"
    manifest.write_text(f"{digest}  another.exe\n", encoding="ascii")
    with pytest.raises(ValueError, match="SHA256SUMS"):
        release_notes("1.2.0", changelog, tmp_path)
    _fake_assets(tmp_path, "1.2.0")
    (tmp_path / "lllarge-v1.2.0-windows-x64.exe").write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA256SUMS"):
        release_notes("1.2.0", changelog, tmp_path)

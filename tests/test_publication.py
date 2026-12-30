"""Offline checks for public-facing documentation and project metadata."""

import re
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree

import pytest

from lllarge.i18n import catalog
from scripts import coverage_badge

ROOT = Path(__file__).resolve().parents[1]


def test_readme_local_links_and_attribution():
    readme = (ROOT / "README.md").read_text("utf-8")
    notice = (ROOT / "LICENSE").read_text("utf-8")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    for value in ("Igor Stolyarov", "https://github.com/istoliarov/lllarge"):
        assert value in notice and value in readme
    assert project["license"] == "LicenseRef-lllarge-Attribution"
    assert "AS IS" in notice
    paths = re.findall(r'(?:\]\(|(?:href|src)=")([^)"#\s]+)', readme)
    assert "assets/coverage.svg" in paths
    for path in paths:
        if "://" not in path:
            assert (ROOT / path).is_file(), path


@pytest.mark.parametrize(("code", "language"), [("en", "en-US"), ("ru", "ru-RU")])
def test_user_guides_match_navigation_and_ui(code, language):
    guide = f"guide/{code}.md"
    assert guide in (ROOT / "mkdocs.yml").read_text("utf-8")
    page = (ROOT / "docs" / guide).read_text("utf-8")
    index = (ROOT / "docs/index.md").read_text("utf-8")
    for section in ("start", "upload", "download", "resume", "help"):
        assert f'{guide}#{section}' in index
        assert f'id="{section}"' in page
    for key in ("settings", "new_task", "check", "to_icloud", "to_computer", "choose_folder",
                "verify_by_content", "resume", "view_journal", "export_journal", "check_now"):
        assert catalog(language)["ui." + key] in page, key


def test_coverage_badge_follows_measured_value(tmp_path, monkeypatch):
    class Report:
        def load(self):
            pass

        def report(self, file):
            return 92.8

    badge = tmp_path / "coverage.svg"
    monkeypatch.setattr(coverage_badge, "BADGE", badge)
    monkeypatch.setattr(coverage_badge, "Coverage", Report)
    monkeypatch.setattr(sys, "argv", ["coverage_badge.py"])
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    coverage_badge.main()
    assert ElementTree.parse(badge).getroot().attrib["aria-label"] == "Coverage 93%"
    monkeypatch.setattr(sys, "argv", ["coverage_badge.py", "--check"])
    coverage_badge.main()
    badge.write_text(coverage_badge.render(77), encoding="utf-8")
    with pytest.raises(SystemExit, match="Refresh"):
        coverage_badge.main()
    with pytest.raises(ValueError):
        coverage_badge.render(101)

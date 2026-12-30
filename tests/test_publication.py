"""Offline checks for public-facing documentation and project metadata."""

import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree

import pytest

from lllarge.i18n import catalog
from scripts import coverage_badge

ROOT = Path(__file__).resolve().parents[1]
READMES = {"en": "README.md", "ru": "README.ru.md"}


@pytest.mark.parametrize("code", READMES)
def test_readme_local_links_and_attribution(code):
    readme = (ROOT / READMES[code]).read_text("utf-8")
    notice = (ROOT / "LICENSE").read_text("utf-8")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    for value in ("Igor Stolyarov", "https://github.com/istoliarov/lllarge"):
        assert value in notice and value in readme
    assert project["readme"] == READMES["en"]
    assert project["license"] == "LicenseRef-lllarge-Attribution"
    assert "AS IS" in notice
    paths = re.findall(r'(?:\]\(|(?:href|src)=")([^)"#\s]+)', readme)
    assert "assets/coverage.svg" in paths
    assert f"assets/tasks-{code}.png" in paths
    suffix = ".ru" if code == "ru" else ""
    for stem in ("CONTRIBUTING", "SECURITY"):
        doc = f"{stem}{suffix}.md"
        assert doc in paths
        alternate = f"{stem}{'' if suffix else '.ru'}.md"
        assert alternate in (ROOT / doc).read_text("utf-8")
    other = "ru" if code == "en" else "en"
    assert READMES[other] in paths
    assert set(re.findall(r"/guide/(en|ru)(?:/|\.md)", readme)) == {code}
    if code == "en":
        assert not re.search(r"[А-Яа-яЁё]", readme.replace("Русский", ""))
    labels = catalog("en-US" if code == "en" else "ru-RU")
    for key in ("new_task", "add_folder", "choose_folder", "download_all", "export_journal"):
        assert labels[f"ui.{key}"] in readme, key
    for path in paths:
        if "://" not in path:
            assert (ROOT / path).is_file(), path


@pytest.mark.parametrize(("code", "language"), [("en", "en-US"), ("ru", "ru-RU")])
def test_user_guides_match_navigation_and_ui(code, language):
    guide = f"guide/{code}.md"
    assert guide in (ROOT / "mkdocs.yml").read_text("utf-8")
    page = (ROOT / "docs" / guide).read_text("utf-8")
    home = ROOT / ("docs/index.md" if code == "en" else "docs/ru/index.md")
    index = home.read_text("utf-8")
    assert f"lang: {code}" in index
    assert ("guide/ru.md" if code == "en" else "guide/en.md") not in index
    assert 'id="update"' in page
    for section in ("start", "storage", "upload", "download", "resume", "help"):
        assert f"{guide}#{section}" in index
        assert f'id="{section}"' in page
    for key in (
        "settings",
        "new_task",
        "check",
        "to_icloud",
        "to_computer",
        "choose_folder",
        "verify_by_content",
        "resume",
        "view_journal",
        "export_journal",
        "check_now",
    ):
        assert catalog(language)["ui." + key] in page, key


def test_public_guides_and_sitemap():
    docs = ROOT / "docs"
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    site = project["urls"]["Documentation"]
    assert site == "https://istoliarov.github.io/lllarge/"
    locations = ElementTree.parse(docs / "sitemap.xml").findall(".//{*}loc")
    expected = {site, site + "ru/"}
    titles, descriptions = set(), set()
    for path in ("index.md", "ru/index.md", "guide/en.md", "guide/ru.md"):
        text = (docs / path).read_text("utf-8")
        _, header, body = text.split("---\n", 2)
        meta = dict(line.split(": ", 1) for line in header.splitlines())
        assert "iCloud" in meta["title"] and "Windows" in meta["title"]
        titles.add(meta["title"])
        descriptions.add(meta["description"])
        assert len(re.findall(r"^# ", body, re.MULTILINE)) == 1
        if path.startswith("guide/"):
            code = Path(path).stem
            readme = (ROOT / READMES[code]).read_text("utf-8")
            assert meta["lang"] == code and meta["permalink"] == f"/guide/{code}/"
            url = site + meta["permalink"].lstrip("/")
            assert url in readme
            expected.add(url)
            for anchor in re.findall(rf"(?:{re.escape(url)}|docs/{path})#([\w-]+)", readme):
                assert f'id="{anchor}"' in body
    assert len(titles) == len(descriptions) == 4
    assert sorted(loc.text for loc in locations) == sorted(expected)


def test_site_preview_and_localized_issue_forms():
    preview = ROOT / "docs/assets/social-preview.png"
    content = preview.read_bytes()
    assert content[:8] == b"\x89PNG\r\n\x1a\n" and len(content) < 1_000_000
    assert (int.from_bytes(content[16:20]), int.from_bytes(content[20:24])) == (1280, 640)
    assert preview.name in (ROOT / "docs/_layouts/default.html").read_text("utf-8")
    for kind in ("bug_report", "feature_request"):
        for suffix in ("", ".ru"):
            form = ROOT / ".github/ISSUE_TEMPLATE" / f"{kind}{suffix}.yml"
            assert f"SECURITY{suffix}.md" in form.read_text("utf-8")


def test_site_language_switch():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the website language tests")
    subprocess.run([node, str(ROOT / "tests/site_language.cjs")], check=True, timeout=10)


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

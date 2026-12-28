"""Synthetic metadata and HTTP only, including the GitHub token."""

import io
import re
import tomllib
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from scripts import check_dependencies as policy

NOW = datetime(2026, 12, 27, 21, 0, tzinfo=UTC)
REPO = "fastapi/fastapi"


def test_dependency_reports_match_project_and_lock():
    root = policy.ROOT
    direct = policy.inventory(root)
    reports = root / "docs" / "research"
    snapshot = (reports / "dependencies.md").read_text(encoding="utf-8")
    assert set(re.findall(r"^\| \[([\w.-]+/[\w.-]+)\]", snapshot, re.M)) == set(direct.values())
    with (root / "uv.lock").open("rb") as stream:
        lock = tomllib.load(stream)
    expected = {
        (p["name"], p["version"])
        for p in lock["package"]
        if p["name"] != "lllarge" and p["name"] not in direct
    }
    report = (reports / "transitive-dependencies.md").read_text(encoding="utf-8")
    assert set(re.findall(r"^\| `([a-z0-9-]+)` ([^ ]+) \|", report, re.M)) == expected


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    project = tmp_path / "pyproject.toml"
    project.write_text(
        """
        [project]
        dependencies = ['FastAPI>=0.1', 'icloudpd==1.37.0']
        [project.optional-dependencies]
        ui = ['pywebview']
        [tool.uv.sources.icloudpd]
        url = 'https://files.pythonhosted.org/packages/aa/icloudpd-1.37.0-py3-none-any.whl'
        [build-system]
        requires = ['hatchling>=1.0']
        [dependency-groups]
        build = ['pyinstaller']
        docs = ['zensical']
        dev = ['pytest_asyncio', 'coverage[toml]>=7', {include-group = 'docs'}]
        """,
        encoding="utf-8",
    )
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "  - uses: actions/checkout@v7 # example\n"
        "  - uses: './.github/actions/local'\n"
        "  # - uses: unused/action@v1\n",
        encoding="utf-8",
    )
    (workflows / "release.yaml").write_text(
        '  uses: "actions/setup-python@v6"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(policy, "ROOT", tmp_path)
    monkeypatch.setattr(policy, "github", Mock(side_effect=AssertionError("not offline")))
    return project, workflows


def test_offline_inventory_includes_all_scopes(inventory, capsys):
    assert set(policy.inventory(policy.ROOT)) == {
        "fastapi",
        "icloudpd",
        "pywebview",
        "hatchling",
        "pyinstaller",
        "zensical",
        "pytest-asyncio",
        "coverage",
        "uv",
        "actions/checkout",
        "actions/setup-python",
    }
    assert policy.main(["--offline"]) == 0
    assert "metrics not checked" in capsys.readouterr().out


@pytest.mark.parametrize("unmapped", ["package", "action", "override", "direct"])
def test_reject_unmapped_dependencies_before_requests(inventory, unmapped, capsys):
    project, workflows = inventory
    if unmapped == "action":
        (workflows / "other.yml").write_text("- uses: other/example@v1\n", encoding="utf-8")
    else:
        source = project.read_text(encoding="utf-8")
        replacements = {
            "package": ("FastAPI", "unknown"),
            "override": ("files.pythonhosted.org", "untrusted.invalid"),
            "direct": ("FastAPI>=0.1", "fastapi @ https://untrusted.invalid/fake"),
        }
        project.write_text(source.replace(*replacements[unmapped]), encoding="utf-8")
    assert policy.main([]) == 1
    assert "untrusted.invalid" not in capsys.readouterr().out
    policy.github.assert_not_called()


@pytest.mark.parametrize(
    "repo,stars,archived,age,release_age,draft,expected",
    [
        (REPO, 1000, False, 30, None, False, "OK"),
        (REPO, 999, False, 1, None, False, "FAIL"),
        (REPO, 5000, True, 1, 3, False, "FAIL"),
        (REPO, 1000, False, 31, 30, False, "OK"),
        (REPO, 1000, False, 31, 1, True, "FAIL"),
        (REPO, 1000, False, 31, 31, False, "FAIL"),
        ("actions/checkout", 5000, False, 31, None, False, "FAIL"),
        ("actions/checkout", 5000, True, 31, None, False, "FAIL"),
    ],
)
def test_metrics(monkeypatch, repo, stars, archived, age, release_age, draft, expected):
    def date(days):
        return (NOW - timedelta(days=days)).isoformat()

    responses = {
        "": {"stargazers_count": stars, "archived": archived, "pushed_at": date(0)},
        "/commits?per_page=1": [{"commit": {"committer": {"date": date(age)}}}],
        "/releases?per_page=100": (
            [{"published_at": date(release_age), "draft": draft}] if release_age else []
        ),
    }
    monkeypatch.setattr(policy, "github", lambda repo, endpoint: responses[endpoint])
    assert policy.assess(repo, NOW)[0] == expected


def test_cli_status_and_sanitized_errors(monkeypatch, capsys):
    monkeypatch.setattr(policy, "inventory", lambda _: {"fastapi": REPO})
    for result, status in (("OK", 0), ("FAIL", 1), ("ERROR", 1)):
        monkeypatch.setattr(policy, "assess", Mock(return_value=(result, "summary")))
        assert policy.main([]) == status
    monkeypatch.setattr(policy, "assess", Mock(side_effect=OSError("private detail")))
    assert policy.main([]) == 1
    assert "private detail" not in capsys.readouterr().out


def test_github_https_rejects_redirects_and_unknown_paths(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    factory = Mock()
    monkeypatch.setattr(policy.http.client, "HTTPSConnection", factory)
    for repo, path in (("untrusted/example", ""), (REPO, "https://untrusted.invalid/")):
        with pytest.raises(ValueError):
            policy.github(repo, path)
    factory.assert_not_called()
    response = io.BytesIO(b"private detail")
    response.status = 302
    client = factory.return_value
    client.getresponse.return_value = response
    with pytest.raises(policy.GitHubError, match="^GitHub HTTP 302$"):
        policy.github(REPO, "")
    factory.assert_called_once_with("api.github.com", timeout=15)
    assert client.request.call_args.args == ("GET", f"/repos/{REPO}")
    assert client.request.call_args.kwargs["headers"]["Authorization"] == "Bearer synthetic-token"
    client.close.assert_called_once()

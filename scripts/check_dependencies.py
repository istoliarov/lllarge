"""Check direct dependency repositories and workflow actions against GitHub policy."""

import argparse
import http.client
import json
import os
import re
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MIN_STARS = 1000
MAX_AGE = timedelta(days=30)

# Only these public repositories can receive requests. Never derive an API URL from
# a package name, action reference, dependency source or server-supplied link.
PACKAGES = {
    "coverage": "coveragepy/coveragepy",
    "fastapi": "fastapi/fastapi",
    "hatchling": "pypa/hatch",
    "httpx2": "pydantic/httpx2",
    "icloudpd": "icloud-photos-downloader/icloud_photos_downloader",
    "platformdirs": "tox-dev/platformdirs",
    "pydantic": "pydantic/pydantic",
    "pyinstaller": "pyinstaller/pyinstaller",
    "pymdown-extensions": "facelessuser/pymdown-extensions",
    "pytest": "pytest-dev/pytest",
    "pytest-asyncio": "pytest-dev/pytest-asyncio",
    "pywebview": "r0x0r/pywebview",
    "requests": "psf/requests",
    "ruff": "astral-sh/ruff",
    "uv": "astral-sh/uv",
    "uvicorn": "Kludex/uvicorn",
    "zensical": "zensical/zensical",
}
ACTIONS = {"actions/checkout", "actions/setup-python", "astral-sh/setup-uv"}
_USES = re.compile(r"""(?:^\s*(?:-\s*)?|[,{]\s*)["']?uses["']?\s*:\s*([^\s,}#]*)""")
_ENDPOINTS = ("", "/commits?per_page=1", "/releases?per_page=100")


class GitHubError(Exception):
    """HTTP status only, with no request headers or server-supplied error text."""


def inventory(root: Path) -> dict[str, str]:
    with (root / "pyproject.toml").open("rb") as stream:
        config = tomllib.load(stream)
    project = config["project"]
    groups = config.get("dependency-groups", {})
    lists = [
        project["dependencies"],
        config["build-system"]["requires"],
        *project.get("optional-dependencies", {}).values(),
        *groups.values(),
    ]
    upstreams = {"uv": PACKAGES["uv"]}
    for requirements in lists:
        for req in requirements:
            if isinstance(req, dict) and req.get("include-group") in groups:
                continue  # Every group is already included above.
            if not isinstance(req, str) or "@" in req:
                raise ValueError("review dependency source or group reference")
            match = re.match(r"\s*([\w.-]+)(?=\s|[\[<>=~!;(]|$)", req, flags=re.ASCII)
            if not match:
                raise ValueError("unrecognized package requirement")
            name = re.sub(r"[-_.]+", "-", match[1]).lower()
            if name not in PACKAGES:
                raise ValueError(f"unmapped dependency {name}")
            upstreams[name] = PACKAGES[name]

    for name, source in config.get("tool", {}).get("uv", {}).get("sources", {}).items():
        if not (
            name == "icloudpd"
            and isinstance(source, dict)
            and set(source) == {"url"}
            and isinstance(source["url"], str)
            and re.fullmatch(
                r"https://files\.pythonhosted\.org/packages/[a-f0-9/]+/"
                r"icloudpd-[0-9.]+-py3-none-any\.whl",
                source["url"],
            )
        ):
            raise ValueError("review unrecognized tool.uv.sources override")

    for path in (root / ".github" / "workflows").glob("*.y*ml"):
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for match in _USES.finditer(line):
                action = match[1].strip("'\"")
                if action.startswith("./"):
                    continue
                owner_repo, _, ref = action.partition("@")
                repo = "/".join(owner_repo.lower().split("/")[:2])
                if not ref or repo not in ACTIONS:
                    raise ValueError(f"unmapped action in {path.name} line {number}")
                upstreams[repo] = repo
    return upstreams


def github(repo: str, endpoint: str) -> Any:
    if (repo not in PACKAGES.values() and repo not in ACTIONS) or endpoint not in _ENDPOINTS:
        raise ValueError("unapproved API request")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "lllarge-dependency-policy"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    # No redirect following, including for renamed repositories. Review the map first.
    connection = http.client.HTTPSConnection("api.github.com", timeout=15)
    try:
        connection.request("GET", f"/repos/{repo}{endpoint}", headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise GitHubError(f"GitHub HTTP {response.status}")
        return json.load(response)
    finally:
        connection.close()


def assess(repo: str, now: datetime) -> tuple[str, str]:
    meta = github(repo, "")
    stars = int(meta["stargazers_count"])
    if meta["archived"]:
        return "FAIL", f"{stars} stars, archived"
    if stars < MIN_STARS:
        return "FAIL", f"{stars} stars, need {MIN_STARS}"

    # GitHub lists commits on the default branch when sha is omitted. pushed_at
    # includes activity on other branches and isn't evidence of an accepted change.
    head = github(repo, "/commits?per_page=1")[0]
    commit = datetime.fromisoformat(head["commit"]["committer"]["date"])
    if now - MAX_AGE <= commit <= now:
        return "OK", f"{stars} stars, default branch commit {commit.date()}"
    releases = github(repo, "/releases?per_page=100")
    published = [
        datetime.fromisoformat(r["published_at"])
        for r in releases
        if r.get("published_at") and not r["draft"]
    ]
    recent = [date for date in published if now - MAX_AGE <= date <= now]
    if recent:
        return "OK", f"{stars} stars, published release {max(recent).date()}"
    last = max(published).date() if published else "none"
    return "FAIL", (
        f"{stars} stars, default branch commit {commit.date()}, last release {last}, "
        f"no activity in {MAX_AGE.days} days, review required"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Check mapping coverage only")
    args = parser.parse_args(argv)
    try:
        upstreams = inventory(ROOT)
    except ValueError as exc:
        print(f"FAIL {exc}")
        return 1
    if args.offline:
        print(f"Mapped {len(upstreams)} direct dependencies. GitHub metrics not checked.")
        return 0
    failed = False
    now = datetime.now(UTC)
    for name, repo in sorted(upstreams.items()):
        try:
            result, reason = assess(repo, now)
        except GitHubError as exc:
            result, reason = "ERROR", str(exc)
        except (
            OSError,
            http.client.HTTPException,
            LookupError,
            TypeError,
            ValueError,
            AttributeError,
            RuntimeError,
        ) as exc:
            result, reason = "ERROR", type(exc).__name__
        print(f"{result} {name} ({repo}) {reason}")
        failed |= result != "OK"
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

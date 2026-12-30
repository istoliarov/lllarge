"""Validate the Windows build version and prepare release notes for GitHub."""

import argparse
import hashlib
import re
import tomllib
from pathlib import Path

from lllarge import __version__

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")


def check_version(project: str, runtime: str, tag: str | None) -> str:
    if not VERSION.fullmatch(project) or runtime != project:
        raise ValueError(f"Invalid or inconsistent version: project={project}, runtime={runtime}")
    if tag is not None and tag != f"v{project}":
        raise ValueError(f"Expected tag v{project}, got {tag!r}")
    return project


def release_notes(version: str, changelog: str, dist: Path) -> str:
    sections = re.split(r"^## ", changelog, flags=re.MULTILINE)[1:]
    entries = [s for s in sections if s.startswith(f"[{version}] - ")]
    if len(entries) != 1 or not (changes := entries[0].partition("\n")[2].strip()):
        raise ValueError(f"Expected one non-empty changelog section for {version}")

    # Publish the English overview first while retaining earlier changelog formats.
    local, delimiter, english = changes.partition("### English\n")
    if delimiter:
        changes = f"### English\n\n{english.strip()}\n\n### Русский\n\n{local.strip()}"

    name = f"lllarge-v{version}-windows-x64.exe"
    with (dist / name).open("rb") as binary:
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
    if (dist / "SHA256SUMS.txt").read_text(encoding="ascii").strip() != f"{digest}  {name}":
        raise ValueError(f"SHA256SUMS.txt does not match {name}")

    return (
        f"{changes}\n\n### Windows x64\n\n"
        f"Download and run `{name}`. Installation is optional. "
        f"For a demo without an Apple ID, run `.\\{name} --mock`.\n\n"
        f"Скачайте `{name}` и запустите двойным щелчком. Установка не требуется. "
        f"Для демонстрации без Apple ID используйте `.\\{name} --mock`.\n\n"
        f"**SHA-256** `{digest}`\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag")
    parser.add_argument("--dist", type=Path, help="Check published assets and write release notes")
    args = parser.parse_args()
    with (ROOT / "pyproject.toml").open("rb") as metadata:
        version = check_version(tomllib.load(metadata)["project"]["version"], __version__, args.tag)
    if args.dist:
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        notes = release_notes(version, changelog, args.dist)
        (args.dist / "release-notes.md").write_text(notes, encoding="utf-8")
    print(version)


if __name__ == "__main__":
    main()

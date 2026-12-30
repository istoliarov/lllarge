"""Render a local README badge from the same coverage data as the CI report."""

from __future__ import annotations

import argparse
import io
import os
from pathlib import Path

from coverage import Coverage

BADGE = Path(__file__).resolve().parents[1] / "assets" / "coverage.svg"


def render(percent: int) -> str:
    if not 0 <= percent <= 100:
        raise ValueError("Coverage must be between 0 and 100")
    color = "#16834b" if percent >= 90 else "#986309" if percent >= 75 else "#b33a38"
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="112" height="20"
  role="img" aria-label="Coverage {percent}%">
  <title>Line coverage {percent}%</title>
  <clipPath id="round"><rect width="112" height="20" rx="3"/></clipPath>
  <g clip-path="url(#round)">
    <path fill="#48515c" d="M0 0h72v20H0z"/>
    <path fill="{color}" d="M72 0h40v20H72z"/>
  </g>
  <g fill="#fff" text-anchor="middle" font-family="Verdana,Arial,sans-serif" font-size="11">
    <text x="36" y="14">coverage</text>
    <text x="92" y="14">{percent}%</text>
  </g>
</svg>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check the committed badge")
    args = parser.parse_args()
    report = Coverage()
    report.load()
    percent = round(report.report(file=io.StringIO()))
    svg = render(percent)
    print(f"Line coverage {percent}%")
    if args.check:
        if summary := os.getenv("GITHUB_STEP_SUMMARY"):
            with Path(summary).open("a", encoding="utf-8") as stream:
                stream.write(f"### Line coverage · {percent}%\n")
        if not BADGE.exists() or BADGE.read_text("utf-8") != svg:
            raise SystemExit(
                "Refresh the badge with uv run --no-sync python scripts/coverage_badge.py"
            )
    else:
        BADGE.write_text(svg, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()

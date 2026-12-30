"""Exercise duplicate summaries with synthetic counts and no filesystem scan."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_empty_and_nonempty_duplicate_summaries(ru_ui):
    html = ru_ui.read_text(encoding="utf-8")
    cards = html.split('getElementById("dr-kpis")', 1)[1].split("`;", 1)[0]
    assert cards.count("duplicateSummary(") == 2
    assert "−" not in cards

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to run the UI formatting functions")
    script = html[html.index("function fmtBytes(") : html.index("function escapeHtml(")]
    start = html.index("function duplicateSummary(")
    end = html.index('document.getElementById("btn-run-dryrun")', start)
    script += html[start:end]
    script += """
        const assert = require("node:assert/strict");
        const text = (count, bytes) => duplicateSummary(count, bytes)
          .replace(/<[^>]+>/g, " ").trim().replace(/ +/g, " ");
        assert.equal(text(0, 0), "—");
        assert.equal(text(2, 3145728), "2 3,0 МБ");
        assert.equal(text(1, 0), "1 0 Б");
    """
    subprocess.run([node, "-"], input=script.encode("utf-8"), timeout=10, check=True)


def test_copy_confirmation_and_plan_lifecycle(ru_ui):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to run the mocked UI")
    subprocess.run(
        [node, str(Path(__file__).with_name("copy_ui.cjs")), str(ru_ui)],
        timeout=10,
        check=True,
    )

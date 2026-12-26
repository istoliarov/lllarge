"""Check job controls without starting the app or connecting to iCloud."""

import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parents[1] / "src/lllarge/web/static/index.html"


def test_jobs_with_mock_requests():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for the synthetic UI tests")
    subprocess.run(
        [node, str(Path(__file__).with_name("jobs_ui.cjs")), str(UI)],
        check=True,
        timeout=10,
    )

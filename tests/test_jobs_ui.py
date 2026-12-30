"""Check job controls without starting the app or connecting to iCloud."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_jobs_with_mock_requests(ru_ui):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for the synthetic UI tests")
    subprocess.run(
        [node, str(Path(__file__).with_name("jobs_ui.cjs")), str(ru_ui)],
        check=True,
        timeout=10,
    )

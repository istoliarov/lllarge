"""Run the bundled Smart Switch UI with a synthetic DOM and fake API."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_smart_switch_ui(ru_ui):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the Smart Switch UI")
    subprocess.run(
        [node, str(Path(__file__).with_name("smart_switch_ui.cjs")), str(ru_ui)],
        check=True,
        timeout=15,
    )

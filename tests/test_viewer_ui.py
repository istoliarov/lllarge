"""Run the packaged viewer against a synthetic gallery and media element."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("script", ["viewer_ui.cjs", "gallery_media.cjs"])
def test_viewer_controls_and_resource_lifetime(ru_ui: Path, script: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for UI checks")
    subprocess.run(
        [node, str(Path(__file__).with_name(script)), str(ru_ui)],
        check=True,
        timeout=10,
    )

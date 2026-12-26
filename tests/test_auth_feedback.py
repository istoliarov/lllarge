"""Check login controls and exercise the real UI handlers with synthetic requests."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parents[1] / "src/lllarge/web/static/index.html"


def test_auth_actions_have_progress_labels_and_respect_reduced_motion():
    html = UI.read_text(encoding="utf-8")
    actions = set(re.findall(r'onAuthAction\("([^"]+)"', html))
    assert actions == {
        "btn-login", "btn-2fa", "btn-resend-2fa", "btn-cancel-2fa", "btn-refresh-auth", "btn-logout"
    }
    for action in actions:
        button = html.split(f'id="{action}">', 1)[1].split("</button>", 1)[0]
        assert re.search(r'<span class="auth-wait">[^<]+…</span>', button)
    assert 'id="auth-announcement" role="status"' in html
    motion = html.split("@media (prefers-reduced-motion: no-preference)", 1)[1].split("}", 1)[0]
    assert "animation: auth-spin" in motion


def test_auth_requests_with_virtual_time_and_delayed_responses():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed to exercise the browser handlers without a display")
    subprocess.run(
        [node, str(Path(__file__).with_name("auth_feedback.cjs")), str(UI)],
        check=True,
        timeout=10,
    )

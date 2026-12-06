import shutil
import subprocess
from pathlib import Path

import pytest


def test_service_worker_tab_handling():
    """The extension's service worker in Node, against stand-in chrome.* APIs (tests/background-harness.mjs)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    harness = Path(__file__).with_name("background-harness.mjs")
    run = subprocess.run([node, str(harness)], capture_output=True, timeout=60, encoding="utf-8", errors="replace")
    assert run.stdout.strip() == "passed", run.stdout + run.stderr

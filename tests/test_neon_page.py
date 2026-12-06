import os
import shutil
import subprocess
from pathlib import Path

import pytest


def _run_fixture(name: str, tmp_path: Path) -> str:
    chrome = shutil.which("chrome") or shutil.which("chromium") or shutil.which("google-chrome")
    if not chrome:
        installed = Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe"
        if not installed.is_file():
            pytest.skip("local Chrome is unavailable")
        chrome = str(installed)
    fixture = Path(__file__).with_name(name).resolve()
    run = subprocess.run(
        [chrome, "--headless", "--disable-background-networking", "--no-first-run",
         f"--user-data-dir={tmp_path / 'profile'}", "--virtual-time-budget=30000", "--dump-dom", fixture.as_uri()],
        capture_output=True, timeout=45, encoding="utf-8", errors="replace", check=True,
    )
    return run.stdout


def test_real_chrome_composer(tmp_path):
    out = _run_fixture("neon-composer.html", tmp_path)
    assert '<output id="result">passed</output>' in out, out


def test_hidden_tab_timers_and_frames(tmp_path):
    """src/neon-page.js runs due timers and waiting frames on wake-ups in a hidden tab, each only once."""
    out = _run_fixture("neon-page-timers.html", tmp_path)
    assert '<output id="result">passed</output>' in out, out

"""Tests for the working folder's overview in the startup prompt."""

import shutil
import subprocess
from pathlib import Path

import pytest

from win_gemini_cli import overview
from win_gemini_cli.models import ExecutionContext
from win_gemini_cli.overview import MAX_ENTRIES, folder_overview
from win_gemini_cli.protocol import build_bootstrap_prompt
from win_gemini_cli.tools import get_all_tools


@pytest.fixture
def no_git(monkeypatch):
    """Read the folder from disk, as outside a Git checkout, wherever the test runs."""
    monkeypatch.setattr(overview, "_git", lambda *_args: None)


def test_outside_git_it_lists_the_folders_and_files_but_not_caches_or_hidden_ones(tmp_path: Path, no_git):
    assert folder_overview(tmp_path) == "The folder is empty."
    for name in ("src", "Docs", "node_modules", "__pycache__", ".git", ".venv"):
        (tmp_path / name).mkdir()
    for name in ("README.md", "app.py", ".env"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    assert folder_overview(tmp_path) == "The folder holds: Docs/, src/, app.py, README.md."
    assert folder_overview(tmp_path / "missing") == ""


def test_a_crowded_folder_shows_the_first_entries_and_how_many_more(tmp_path: Path, no_git):
    for n in range(MAX_ENTRIES + 5):
        (tmp_path / f"f{n:03}.txt").write_text("x", encoding="utf-8")
    text = folder_overview(tmp_path)
    assert text.startswith("The folder holds: f000.txt, f001.txt,")
    assert text.endswith(f"f{MAX_ENTRIES - 1:03}.txt, and 5 more.")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_in_a_git_checkout_it_counts_each_folders_files_and_leaves_out_ignored_ones(tmp_path: Path):
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "work")
    assert folder_overview(tmp_path) == "The folder is a Git checkout on branch `work` and is empty."
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    for path in ("src/a.py", "src/pkg/b.py", "tests/test_a.py", "build/out.bin", "README.md", ".gitignore"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("x", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    git("add", "src")  # tracked or not, files Git does not ignore are listed
    assert folder_overview(tmp_path) == ("The folder is a Git checkout on branch `work` and holds: src/ (2 files), "
                                         "tests/ (1 file), .gitignore, README.md.")


def test_the_startup_prompt_says_what_the_folder_holds_and_stays_short(tmp_path: Path, no_git):
    for n in range(60):
        (tmp_path / f"some-rather-long-folder-name-{n:02}").mkdir()
    ctx = ExecutionContext(cwd=tmp_path, captures_dir=tmp_path / ".caps", session_dir=tmp_path / ".logs")
    prompt = build_bootstrap_prompt(get_all_tools(), ctx)
    first = prompt.splitlines()[1]
    assert first.startswith("This chat can use a Windows PC through chatcode")
    assert prompt.splitlines()[2].startswith("The folder holds: some-rather-long-folder-name-00/,")
    assert "and 20 more." in prompt
    assert len(prompt) < 4000

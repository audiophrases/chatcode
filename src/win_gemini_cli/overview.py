"""A one-line overview of the working folder, for the startup prompt: what is in it, so the chat need not ask first."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections import Counter
from pathlib import Path

MAX_ENTRIES = 40
# Folders a listing outside Git leaves out: tools' caches and installed packages, never the user's own work.
_SKIPPED = {"node_modules", "__pycache__", "venv", "site-packages", "$recycle.bin", "system volume information"}


def _git(folder: Path, *args: str) -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    try:
        proc = subprocess.run([git, "-C", str(folder), *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=5, stdin=subprocess.DEVNULL,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _entries_from_git(folder: Path) -> tuple[Counter[str], list[str]] | None:
    """Each top-level folder with its number of files, and the top-level files, as Git sees them (ignored files
    left out). None outside a Git checkout."""
    listed = _git(folder, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    if listed is None:
        return None
    folders: Counter[str] = Counter()
    files: set[str] = set()
    for path in filter(None, listed.split("\0")):
        top, _, rest = path.partition("/")
        if rest:
            folders[top] += 1
        else:
            files.add(top)
    return folders, sorted(files, key=str.lower)


def _entries_from_disk(folder: Path) -> tuple[list[str], list[str]]:
    folders, files = [], []
    with os.scandir(folder) as found:
        for entry in found:
            if entry.name.startswith(".") or entry.name.lower() in _SKIPPED:
                continue
            try:
                (folders if entry.is_dir() else files).append(entry.name)
            except OSError:
                continue
    return sorted(folders, key=str.lower), sorted(files, key=str.lower)


def folder_overview(folder: Path) -> str:
    """One sentence on what ``folder`` holds: its top-level folders and files, and in a Git checkout its branch and
    each folder's number of files. Empty if the folder cannot be read."""
    from_git = _entries_from_git(folder)
    if from_git is not None:
        counts, files = from_git
        items = [f"{name}/ ({count} file{'' if count == 1 else 's'})" for name, count in
                 sorted(counts.items(), key=lambda item: item[0].lower())] + files
        branch = (_git(folder, "branch", "--show-current") or "").strip()
        where = f"The folder is a Git checkout{f' on branch `{branch}`' if branch else ''}"
    else:
        try:
            names, files = _entries_from_disk(folder)
        except OSError:
            return ""
        items = [f"{name}/" for name in names] + files
        where = "The folder"
    if not items:
        return f"{where} and is empty." if from_git is not None else "The folder is empty."
    shown = ", ".join(items[:MAX_ENTRIES])
    more = f", and {len(items) - MAX_ENTRIES} more" if len(items) > MAX_ENTRIES else ""
    return f"{where} {'and holds' if from_git is not None else 'holds'}: {shown}{more}."

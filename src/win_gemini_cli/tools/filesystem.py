"""Filesystem tools for reading, searching, writing, editing, and safely managing Windows files."""

from __future__ import annotations

import ctypes
import difflib
import fnmatch
import os
import re
import shutil
import sys
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .archives import read_zip_member
from .common import fail, get_bool, get_int, get_str, resolve_windows_path

_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"}
_MAX_SEARCH_FILE_BYTES = 1_500_000
_MAX_EXPLICIT_SEARCH_BYTES = 32 * 1024 * 1024


def _format_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size} B"


def _send_to_recycle_bin(path: Path) -> None:
    """Move a file or directory to the Windows Recycle Bin using SHFileOperationW."""
    if sys.platform != "win32":
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        return

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.SHFileOperationW.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
    shell32.SHFileOperationW.restype = ctypes.c_int

    # SHFileOperationW requires double-null terminated path string.
    double_null_path = str(path) + "\0\0"
    op = SHFILEOPSTRUCTW(
        hwnd=None,
        wFunc=FO_DELETE,
        pFrom=double_null_path,
        pTo=None,
        fFlags=FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI,
        fAnyOperationsAborted=False,
        hNameMappings=None,
        lpszProgressTitle=None,
    )
    res = shell32.SHFileOperationW(ctypes.byref(op))
    if res != 0 or op.fAnyOperationsAborted:
        raise OSError(f"SHFileOperationW failed with code {res}")


def _read_text_smart(path: Path) -> str:
    return _decode_text(path.read_bytes(), str(path))


def _decode_text(raw: bytes, name: str) -> str:
    if b"\x00" in raw[:8192]:
        raise ValueError(f"'{name}' appears to be a binary file ({len(raw)} bytes).")
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _line_ending(text: str) -> str:
    """The line break most of the text's lines end with: CRLF in files made on Windows, else LF."""
    crlf = text.count("\r\n")
    return "\r\n" if crlf and crlf * 2 >= text.count("\n") else "\n"


def _file_line_ending(path: Path) -> str:
    """The line break of an existing file, from its start: what text written to it should use."""
    try:
        with path.open("rb") as fh:
            return _line_ending(fh.read(65536).decode("latin-1"))
    except OSError:
        return "\n"


def _apply_edit(original: str, old_text: str, new_text: str, replace_all: bool) -> tuple[str, int]:
    """Replace ``old_text`` in ``original``, once or with ``replace_all`` everywhere. Returns the new text and how many
    places matched; the text is unchanged unless exactly one matched, or ``replace_all`` is set.

    A chat writes line breaks as LF whatever the file uses, and fs_read shows lines without them, so a line break in
    ``old_text`` matches CRLF or LF, and ``new_text`` takes the file's own line breaks."""
    parts = old_text.replace("\r\n", "\n").split("\n")
    pattern = re.compile(r"\r?\n".join(re.escape(part) for part in parts))
    count = len(pattern.findall(original))
    if count == 0 or (count > 1 and not replace_all):
        return original, count
    ending = _line_ending(original)
    replacement = new_text.replace("\r\n", "\n").replace("\n", ending)
    return pattern.sub(lambda _match: replacement, original, count=0 if replace_all else 1), count


def handle_fs_list(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        target = resolve_windows_path(get_str(args, "path"), ctx.cwd, default=ctx.cwd)
        recursive = get_bool(args, "recursive", False)
        glob_pattern = get_str(args, "glob")
        include_hidden = get_bool(args, "include_hidden", False)
        max_entries = get_int(args, "max_entries", 150, minimum=1, maximum=1000)
    except ValueError as exc:
        return fail(str(exc))

    if not target.exists():
        return fail(f"Path does not exist: {target}")
    if not target.is_dir():
        return fail(f"Path is not a directory: {target}")

    entries: list[str] = []
    truncated = False

    def _iter_items():
        if not recursive:
            with os.scandir(target) as it:
                for entry in sorted(it, key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower())):
                    yield Path(entry.path), entry
        else:
            for root, dirs, files in os.walk(target):
                if not include_hidden:
                    dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in _SKIP_DIRS)
                else:
                    dirs[:] = sorted(dirs)
                for d in dirs:
                    p = Path(root) / d
                    yield p, None
                for f in sorted(files):
                    p = Path(root) / f
                    yield p, None

    try:
        for item_path, dir_entry in _iter_items():
            name = item_path.name
            if not include_hidden and name.startswith("."):
                continue
            if glob_pattern and not fnmatch.fnmatch(name, glob_pattern):
                continue

            try:
                stat = dir_entry.stat(follow_symlinks=False) if dir_entry else item_path.stat()
                is_dir = dir_entry.is_dir(follow_symlinks=False) if dir_entry else item_path.is_dir()
                mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
                size_str = "<DIR>" if is_dir else _format_size(stat.st_size)
            except OSError:
                is_dir = item_path.is_dir()
                mtime = "????-??-?? ??:??"
                size_str = "<DIR>" if is_dir else "?"

            rel = item_path.relative_to(target).as_posix() if recursive else name
            kind = "DIR " if is_dir else "FILE"
            entries.append(f"{kind}  {size_str:>10}  {mtime}  {rel}")
            if len(entries) >= max_entries:
                truncated = True
                break
    except PermissionError as exc:
        return fail(f"Permission denied listing {target}: {exc}")

    header = f"Directory: {target.as_posix()} ({len(entries)} entries shown)"
    if truncated:
        header += f" [capped at {max_entries}]"
    body = "\n".join(entries) if entries else "(empty directory)"
    return ToolExecutionOutput(ok=True, output=f"{header}\n{body}")


def handle_fs_read(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        target = resolve_windows_path(get_str(args, "path", required=True), ctx.cwd)
        start_line = get_int(args, "start_line", 1, minimum=1)
        end_line = get_int(args, "end_line", start_line + 199, minimum=start_line)
        member = get_str(args, "member")
        offset = get_int(args, "offset", 0, minimum=0)
        limit = get_int(args, "limit", 4000, minimum=1, maximum=8000)
    except ValueError as exc:
        return fail(str(exc))

    if not target.exists():
        return fail(f"File does not exist: {target}")
    if target.is_dir():
        return fail(f"Path is a directory, not a file: {target}")

    try:
        raw = read_zip_member(target, member) if member else target.read_bytes()
        if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            content = raw.decode("utf-32")
        elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            content = raw.decode("utf-16")
        else:
            content = _decode_text(raw, member or str(target))
    except (OSError, ValueError, BadZipFile, RuntimeError) as exc:
        return fail(str(exc))

    name = target.as_posix() + (f"!{member}" if member else "")
    if "offset" in args or "limit" in args:
        if "start_line" in args or "end_line" in args:
            return fail("Choose either character offsets or line ranges.")
        end = min(offset + limit, len(content))
        header = f"File: {name} ({len(content)} chars, offset {offset})"
        if end < len(content):
            header += f" Next offset: {end}."
        return ToolExecutionOutput(True, header + "\n" + content[offset:end])

    lines = content.splitlines()
    total_lines = len(lines)
    if total_lines == 0:
        return ToolExecutionOutput(ok=True, output=f"File: {name} (0 lines, empty)")

    start_idx = min(start_line, total_lines) - 1
    end_idx = min(end_line, total_lines)
    width = len(str(end_idx))
    numbered = [f"{i:>{width}}: {lines[i - 1]}" for i in range(start_idx + 1, end_idx + 1)]
    header = f"File: {name} (lines {start_idx + 1}-{end_idx} of {total_lines})"
    return ToolExecutionOutput(ok=True, output=header + "\n" + "\n".join(numbered))


def handle_fs_write(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        target = resolve_windows_path(get_str(args, "path", required=True), ctx.cwd)
        content = get_str(args, "content", required=False)
        if content is None:
            raise ValueError("Missing required string argument 'content'.")
        overwrite = get_bool(args, "overwrite", True)
        append = get_bool(args, "append", False)
        create_parents = get_bool(args, "create_parents", True)
    except ValueError as exc:
        return fail(str(exc))

    if append and not target.exists():
        append = False
    if target.exists() and not overwrite and not append:
        return fail(f"File already exists and overwrite=False: {target}")
    if target.is_dir():
        return fail(f"Target path is an existing directory: {target}")

    # An existing file keeps its line breaks: a chat writes LF, files made on Windows use CRLF.
    if target.is_file() and _file_line_ending(target) == "\r\n":
        content = content.replace("\r\n", "\n").replace("\n", "\r\n")
    try:
        if create_parents:
            target.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with target.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
            action = "Appended"
        else:
            target.write_text(content, encoding="utf-8", newline="\n")
            action = "Wrote"
    except OSError as exc:
        return fail(f"Failed writing {target}: {exc}")

    line_count = len(content.splitlines())
    return ToolExecutionOutput(
        ok=True,
        output=f"{action} {len(content)} chars ({line_count} lines) to {target.as_posix()}",
    )


def handle_fs_edit(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        target = resolve_windows_path(get_str(args, "path", required=True), ctx.cwd)
        old_text = get_str(args, "old_text")
        new_text = get_str(args, "new_text")
        if old_text is None or old_text == "":
            raise ValueError("Argument 'old_text' must be a non-empty string.")
        if new_text is None:
            raise ValueError("Argument 'new_text' is required (use empty string '' to delete).")
        replace_all = get_bool(args, "replace_all", False)
    except ValueError as exc:
        return fail(str(exc))

    if not target.exists() or target.is_dir():
        return fail(f"File does not exist: {target}")

    try:
        original = _read_text_smart(target)
    except (OSError, ValueError) as exc:
        return fail(str(exc))

    updated, count = _apply_edit(original, old_text, new_text, replace_all)
    if count == 0:
        return fail(f"'old_text' was not found in {target.as_posix()}.")
    if count > 1 and not replace_all:
        return fail(
            f"'old_text' matched {count} occurrences in {target.as_posix()}. "
            "Provide more surrounding context or set replace_all=true."
        )

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{target.name}",
            tofile=f"b/{target.name}",
            lineterm="",
        )
    )

    try:
        target.write_text(updated, encoding="utf-8", newline="\n")
    except OSError as exc:
        return fail(f"Failed saving edited file {target}: {exc}")

    replaced_count = count if replace_all else 1
    diff_text = "\n".join(diff_lines[:80])
    return ToolExecutionOutput(
        ok=True,
        output=f"Edited {target.as_posix()} ({replaced_count} replacement(s))\n{diff_text}",
    )


def handle_fs_search(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        root_dir = resolve_windows_path(get_str(args, "path"), ctx.cwd, default=ctx.cwd)
        query = get_str(args, "query", required=True)
        use_regex = get_bool(args, "regex", False)
        case_sensitive = get_bool(args, "case_sensitive", False)
        file_glob = get_str(args, "file_glob") or get_str(args, "glob") or "*"
        context = get_int(args, "context_lines", 0, minimum=0, maximum=20)
        max_matches = get_int(args, "max_matches", 80, minimum=1, maximum=500)
        include_ignored = get_bool(args, "include_ignored", False)
    except ValueError as exc:
        return fail(str(exc))

    if not root_dir.exists():
        return fail(f"Search path does not exist: {root_dir}")

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if use_regex else re.escape(query), flags)
    except re.error as exc:
        return fail(f"Invalid regex '{query}': {exc}")

    matches: list[str] = []
    hits = 0
    skipped_large = 0
    files_to_scan: list[Path] = []
    if root_dir.is_file():
        files_to_scan.append(root_dir)
    else:
        for walk_root, dirs, files in os.walk(root_dir):
            if not include_ignored:
                dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
            for fname in files:
                if fnmatch.fnmatch(fname, file_glob):
                    files_to_scan.append(Path(walk_root) / fname)

    for fpath in files_to_scan:
        try:
            size = fpath.stat().st_size
            if fpath == root_dir and size > _MAX_EXPLICIT_SEARCH_BYTES:
                return fail(f"{fpath} exceeds the 32 MiB limit for a single-file search.")
            if fpath != root_dir and size > _MAX_SEARCH_FILE_BYTES:
                skipped_large += 1
                continue
            text = _read_text_smart(fpath)
        except (OSError, ValueError) as exc:
            if fpath == root_dir:
                return fail(str(exc))
            continue
        rel = fpath.name if root_dir.is_file() else fpath.relative_to(root_dir).as_posix()
        lines = text.splitlines()
        selected: dict[int, int] = {}
        for index, line in enumerate(lines):
            match = pattern.search(line)
            if match:
                selected[index] = max(0, match.start() - 70)
                hits += 1
                if hits >= max_matches:
                    break
        end = 0
        for index in selected:
            for i in range(max(end, index - context), min(len(lines), index + context + 1)):
                start = selected.get(i, 0)
                snippet = lines[i][start:start + 220]
                marker = ("> " if i in selected else "  ") if context else ""
                matches.append(f"{marker}{rel}:{i + 1}: {'…' if start else ''}{snippet.rstrip()}")
                end = i + 1
        if hits >= max_matches:
            break

    header = f"Search '{query}' in {root_dir.as_posix()}: {hits} match(es)"
    if hits >= max_matches:
        header += f" [capped at {max_matches}]"
    if skipped_large:
        header += f" [skipped {skipped_large} large file(s) in directory scan; pass a file path to search one]"
    body = "\n".join(matches) or "(no matches)"
    if len(body) > 64000:
        body = body[:64000] + "\n[output truncated, narrow the search]"
    return ToolExecutionOutput(ok=True, output=header + "\n" + body)


def handle_fs_find(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        root_dir = resolve_windows_path(get_str(args, "path"), ctx.cwd, default=ctx.cwd)
        pattern = get_str(args, "pattern", "*") or "*"
        kind = (get_str(args, "kind", "all") or "all").lower()
        max_results = get_int(args, "max_results", 150, minimum=1, maximum=1000)
        include_ignored = get_bool(args, "include_ignored", False)
    except ValueError as exc:
        return fail(str(exc))

    if kind not in {"all", "file", "dir"}:
        return fail("Argument 'kind' must be one of: all, file, dir.")
    if not root_dir.exists() or not root_dir.is_dir():
        return fail(f"Directory does not exist: {root_dir}")

    results: list[str] = []
    for walk_root, dirs, files in os.walk(root_dir):
        if not include_ignored:
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        if kind in {"all", "dir"}:
            for d in dirs:
                if fnmatch.fnmatch(d, pattern):
                    rel = (Path(walk_root) / d).relative_to(root_dir).as_posix()
                    results.append(f"[DIR]  {rel}")
                    if len(results) >= max_results:
                        break
        if len(results) >= max_results:
            break
        if kind in {"all", "file"}:
            for f in sorted(files):
                if fnmatch.fnmatch(f, pattern):
                    rel = (Path(walk_root) / f).relative_to(root_dir).as_posix()
                    results.append(f"[FILE] {rel}")
                    if len(results) >= max_results:
                        break
        if len(results) >= max_results:
            break

    header = f"Find '{pattern}' in {root_dir.as_posix()}: {len(results)} item(s)"
    return ToolExecutionOutput(ok=True, output=header + ("\n" + "\n".join(results) if results else "\n(none)"))


def handle_fs_manage(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        action = (get_str(args, "action", required=True) or "").lower()
        source = resolve_windows_path(get_str(args, "source", required=True), ctx.cwd)
        dest_raw = get_str(args, "destination")
        permanent = get_bool(args, "permanent", False)
    except ValueError as exc:
        return fail(str(exc))

    if action not in {"move", "copy", "delete", "mkdir"}:
        return fail("Argument 'action' must be one of: move, copy, delete, mkdir.")

    try:
        if action == "mkdir":
            source.mkdir(parents=True, exist_ok=True)
            return ToolExecutionOutput(ok=True, output=f"Created directory: {source.as_posix()}")

        if not source.exists():
            return fail(f"Source path does not exist: {source}")

        if action == "delete":
            if permanent:
                if source.is_dir():
                    shutil.rmtree(source)
                else:
                    source.unlink()
                return ToolExecutionOutput(ok=True, output=f"Permanently deleted: {source.as_posix()}")
            _send_to_recycle_bin(source)
            return ToolExecutionOutput(ok=True, output=f"Moved to Recycle Bin: {source.as_posix()}")

        if not dest_raw:
            return fail(f"Argument 'destination' is required for action='{action}'.")
        dest = resolve_windows_path(dest_raw, ctx.cwd)
        dest.parent.mkdir(parents=True, exist_ok=True)

        if action == "move":
            moved = shutil.move(str(source), str(dest))
            return ToolExecutionOutput(ok=True, output=f"Moved {source.as_posix()} -> {Path(moved).as_posix()}")

        if source.is_dir():
            shutil.copytree(source, dest, dirs_exist_ok=False)
        else:
            if dest.exists() and dest.is_dir():
                dest = dest / source.name
            shutil.copy2(source, dest)
        return ToolExecutionOutput(ok=True, output=f"Copied {source.as_posix()} -> {dest.as_posix()}")
    except OSError as exc:
        return fail(f"Filesystem action '{action}' failed: {exc}")


def build_write_edit_preview(call_tool: str, args: dict[str, Any], ctx: ExecutionContext) -> str | None:
    """Build a human-readable diff/preview string before asking user confirmation."""
    try:
        if call_tool == "fs_edit":
            target = resolve_windows_path(get_str(args, "path", required=True), ctx.cwd)
            old_text = get_str(args, "old_text") or ""
            new_text = get_str(args, "new_text") or ""
            replace_all = get_bool(args, "replace_all", False)
            if target.is_file():
                original = _read_text_smart(target)
                updated, _count = _apply_edit(original, old_text, new_text, replace_all)
                diff = "\n".join(
                    difflib.unified_diff(
                        original.splitlines(),
                        updated.splitlines(),
                        fromfile=f"a/{target.name}",
                        tofile=f"b/{target.name}",
                        lineterm="",
                    )
                )
                return diff[:2000] if diff else None
        elif call_tool == "fs_write":
            content = get_str(args, "content") or ""
            lines = content.splitlines()
            preview = "\n".join(lines[:25])
            if len(lines) > 25:
                preview += f"\n... (+{len(lines) - 25} more lines)"
            return preview[:1500]
    except Exception:
        return None
    return None


FILESYSTEM_TOOLS: list[ToolSpec] = [
    ToolSpec(
        name="fs_list",
        risk=RiskLevel.READ,
        description="List directory entries.",
        parameters={
            "path": "path=cwd",
            "recursive": "bool=false",
            "glob": "optional filename glob",
            "include_hidden": "bool=false",
            "max_entries": "int=150",
        },
        handler=handle_fs_list,
    ),
    ToolSpec(
        name="fs_read",
        risk=RiskLevel.READ,
        description="Read text or JSON by line range or by character offset.",
        parameters={
            "path": "string",
            "start_line": "int=1 (1-based)",
            "end_line": "int=start_line+199 (inclusive)",
            "member": "optional exact ZIP member",
            "offset": "optional 0-based char index",
            "limit": "int=4000 (chars, max 8000)",
        },
        handler=handle_fs_read,
    ),
    ToolSpec(
        name="fs_search",
        risk=RiskLevel.READ,
        description="Search file contents. Pass a file path for large JSON.",
        parameters={
            "path": "path=cwd",
            "query": "string",
            "regex": "bool=false",
            "case_sensitive": "bool=false",
            "file_glob": "filename glob, default * (alias: glob)",
            "context_lines": "0-20 lines before and after each match, > marks hits",
            "max_matches": "int=80",
        },
        handler=handle_fs_search,
    ),
    ToolSpec(
        name="fs_find",
        risk=RiskLevel.READ,
        description="Find paths recursively by filename glob.",
        parameters={
            "path": "path=cwd",
            "pattern": "glob='*'",
            "kind": "all|file|dir (default all)",
            "max_results": "int=150",
        },
        handler=handle_fs_find,
    ),
    ToolSpec(
        name="fs_write",
        risk=RiskLevel.WRITE,
        description="Create, overwrite, or append to a text file.",
        parameters={
            "path": "string",
            "content": "string",
            "overwrite": "bool=true",
            "append": "bool=false",
        },
        handler=handle_fs_write,
    ),
    ToolSpec(
        name="fs_edit",
        risk=RiskLevel.WRITE,
        description="Replace exact text inside an existing file.",
        parameters={
            "path": "string",
            "old_text": "string",
            "new_text": "string",
            "replace_all": "bool=false",
        },
        handler=handle_fs_edit,
    ),
    ToolSpec(
        name="fs_manage",
        risk=RiskLevel.WRITE,
        description="Manage files and directories. Deletes use the Recycle Bin by default.",
        parameters={
            "action": "move|copy|delete|mkdir",
            "source": "path",
            "destination": "path for move/copy",
            "permanent": "bool=false",
        },
        handler=handle_fs_manage,
    ),
]

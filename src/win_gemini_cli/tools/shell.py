"""PowerShell and CMD execution tools for Windows."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .common import fail, get_int, get_str, resolve_windows_path


def find_powershell_executable(preferred: str = "auto") -> str:
    """Resolve PowerShell executable path (pwsh 7+ preferred, fallback to powershell.exe)."""
    pref = preferred.lower().strip()
    if pref == "powershell":
        return shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
    if pref == "pwsh":
        found = shutil.which("pwsh")
        if found:
            return found
    return (
        shutil.which("pwsh")
        or shutil.which("powershell.exe")
        or shutil.which("powershell")
        or "powershell.exe"
    )


def powershell_args(command: str, shell: str) -> list[str]:
    exe = find_powershell_executable(shell)
    wrapped = (
        "$ProgressPreference = 'SilentlyContinue'; "
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        f"{command}"
    )
    return [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped]


def execute_powershell(
    command: str,
    cwd: Path,
    timeout_sec: int = 30,
    shell: str = "auto",
) -> tuple[int, str, str, int]:
    """Run a PowerShell command with UTF-8 output encoding and non-interactive flags."""
    t0 = time.perf_counter()
    proc = subprocess.run(
        powershell_args(command, shell),
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
    )
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return proc.returncode, proc.stdout, proc.stderr, elapsed_ms


def _format_exec_result(
    shell_label: str,
    cwd: Path,
    returncode: int,
    stdout: str,
    stderr: str,
    elapsed_ms: int,
) -> ToolExecutionOutput:
    parts = [f"shell: {shell_label} | cwd: {cwd.as_posix()} | exit_code: {returncode} | duration: {elapsed_ms}ms"]
    if stdout.strip():
        parts.append(f"--- STDOUT ---\n{stdout.rstrip()}")
    if stderr.strip():
        parts.append(f"--- STDERR ---\n{stderr.rstrip()}")
    if not stdout.strip() and not stderr.strip():
        parts.append("(no stdout/stderr output)")
    return ToolExecutionOutput(
        ok=(returncode == 0),
        output="\n".join(parts),
        error=None if returncode == 0 else f"Command exited with code {returncode}",
    )


def handle_win_powershell(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        command = get_str(args, "command", required=True)
        run_cwd = resolve_windows_path(get_str(args, "cwd"), ctx.cwd, default=ctx.cwd)
        timeout_sec = get_int(args, "timeout_sec", 30, minimum=1, maximum=300)
        shell = (get_str(args, "shell", ctx.default_shell) or ctx.default_shell).lower()
    except ValueError as exc:
        return fail(str(exc))

    if not run_cwd.exists() or not run_cwd.is_dir():
        return fail(f"Working directory does not exist: {run_cwd}")
    if shell not in {"auto", "pwsh", "powershell"}:
        return fail("Argument 'shell' must be one of: auto, pwsh, powershell.")

    try:
        rc, out, err, elapsed = execute_powershell(command, run_cwd, timeout_sec=timeout_sec, shell=shell)
        return _format_exec_result("PowerShell", run_cwd, rc, out, err, elapsed)
    except subprocess.TimeoutExpired as exc:
        partial_out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        partial_err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return fail(
            f"PowerShell command timed out after {timeout_sec}s.\n"
            f"Partial STDOUT:\n{partial_out[:2000]}\nPartial STDERR:\n{partial_err[:1000]}"
        )
    except OSError as exc:
        return fail(f"Failed launching PowerShell: {exc}")


def handle_win_cmd(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        command = get_str(args, "command", required=True)
        run_cwd = resolve_windows_path(get_str(args, "cwd"), ctx.cwd, default=ctx.cwd)
        timeout_sec = get_int(args, "timeout_sec", 30, minimum=1, maximum=300)
    except ValueError as exc:
        return fail(str(exc))

    if not run_cwd.exists() or not run_cwd.is_dir():
        return fail(f"Working directory does not exist: {run_cwd}")

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            ["cmd.exe", "/d", "/s", "/c", f"chcp 65001 >nul && {command}"],
            cwd=str(run_cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
        elapsed = int((time.perf_counter() - t0) * 1000)
        return _format_exec_result("cmd.exe", run_cwd, proc.returncode, proc.stdout, proc.stderr, elapsed)
    except subprocess.TimeoutExpired:
        return fail(f"cmd.exe command timed out after {timeout_sec}s.")
    except OSError as exc:
        return fail(f"Failed launching cmd.exe: {exc}")


SHELL_TOOLS: list[ToolSpec] = [
    ToolSpec(
        name="win_powershell",
        risk=RiskLevel.EXEC,
        description="Run a PowerShell command.",
        parameters={
            "command": "string",
            "cwd": "path=cwd",
            "timeout_sec": "int=30 (1-300)",
            "shell": "auto|pwsh|powershell (default session shell)",
        },
        handler=handle_win_powershell,
    ),
    ToolSpec(
        name="win_cmd",
        risk=RiskLevel.EXEC,
        description="Run a cmd.exe command.",
        parameters={
            "command": "string",
            "cwd": "path=cwd",
            "timeout_sec": "int=30 (1-300)",
        },
        handler=handle_win_cmd,
    ),
]

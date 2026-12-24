"""PowerShell and CMD execution tools for Windows."""

from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .common import fail, get_int, get_str, resolve_windows_path


def _installed_pwsh() -> str | None:
    """Find stable PowerShell installations even when the relay has a stale PATH."""
    roots = dict.fromkeys(os.environ.get(key) for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"))
    candidates = []
    for root in roots:
        if not root:
            continue
        try:
            for directory in (Path(root) / "PowerShell").iterdir():
                if not re.fullmatch(r"\d+(?:\.\d+)*", directory.name):
                    continue
                version = tuple(map(int, directory.name.split(".")))
                exe = directory / "pwsh.exe"
                if version[0] >= 7 and exe.is_file():
                    candidates.append((version, str(exe)))
        except OSError:
            continue
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def find_powershell_executable(preferred: str = "auto") -> str:
    """Prefer PowerShell 7+ on PATH or in standard install directories; preserve explicit legacy selection."""
    pref = preferred.lower().strip()
    if pref != "powershell":
        found = shutil.which("pwsh") or shutil.which("pwsh.exe") or _installed_pwsh()
        if found:
            return found
    return shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"


@lru_cache(maxsize=8)
def powershell_version(executable: str) -> tuple[str, str]:
    """Probe the selected executable once per relay process, without loading profiles."""
    try:
        result = subprocess.run(
            [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
             "@{version=$PSVersionTable.PSVersion.ToString();edition=$PSVersionTable.PSEdition}|ConvertTo-Json -Compress"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=True,
            stdin=subprocess.DEVNULL,
        )
        info = json.loads(result.stdout)
        return str(info["version"]), str(info["edition"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return "", ""


def powershell_label(executable: str) -> str:
    version, edition = powershell_version(executable)
    name = "Windows PowerShell" if edition == "Desktop" else "PowerShell"
    return f"{name} {version} ({edition})" if version and edition else f"PowerShell ({Path(executable).name}; version unknown)"


def shell_environment(preferred: str = "auto") -> str:
    executable = find_powershell_executable(preferred)
    try:
        administrator = "yes" if ctypes.windll.shell32.IsUserAnAdmin() else "no"
    except (AttributeError, OSError):
        administrator = "unknown"
    architecture = os.environ.get("PROCESSOR_ARCHITEW6432") or platform.machine() or "unknown"
    system = platform.system()
    os_version = f"{system} {platform.release()} (build {platform.version()})" if system == "Windows" else f"{system} {platform.version()}"
    return (f"Shell: {powershell_label(executable)}; executable: `{executable}`; "
            f"administrator: {administrator}; OS: {os_version}; architecture: {architecture}.")


def powershell_args(command: str, shell: str, *, executable: str | None = None) -> list[str]:
    exe = executable or find_powershell_executable(shell)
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
    *,
    executable: str | None = None,
) -> tuple[int, str, str, int]:
    """Run a PowerShell command with UTF-8 output encoding and non-interactive flags."""
    t0 = time.perf_counter()
    proc = subprocess.run(
        powershell_args(command, shell, executable=executable),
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
        status="warning" if returncode != 0 and stdout.strip() else None,
        exit_code=returncode,
    )


def _format_timeout_result(shell_label: str, cwd: Path, timeout_sec: int, exc: subprocess.TimeoutExpired) -> ToolExecutionOutput:
    def decode(value: bytes | str | None) -> str:
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")

    message = f"{shell_label} command timed out after {timeout_sec}s."
    parts = [f"TIMEOUT: {message}", f"cwd: {cwd.as_posix()} | exit_code: unavailable"]
    stdout, stderr = decode(exc.stdout), decode(exc.stderr)
    if stdout.strip():
        parts.append(f"Partial STDOUT:\n{stdout.rstrip()}")
    if stderr.strip():
        parts.append(f"Partial STDERR:\n{stderr.rstrip()}")
    return ToolExecutionOutput(ok=False, output="\n".join(parts), error=message, status="timeout")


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
        executable = find_powershell_executable(shell)
        label = powershell_label(executable)
        rc, out, err, elapsed = execute_powershell(command, run_cwd, timeout_sec=timeout_sec, shell=shell, executable=executable)
        return _format_exec_result(label, run_cwd, rc, out, err, elapsed)
    except subprocess.TimeoutExpired as exc:
        return _format_timeout_result("PowerShell", run_cwd, timeout_sec, exc)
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
    except subprocess.TimeoutExpired as exc:
        return _format_timeout_result("cmd.exe", run_cwd, timeout_sec, exc)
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

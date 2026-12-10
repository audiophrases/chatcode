"""Background applications owned by a relay session, including their child processes."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .common import fail, get_str
from .shell import powershell_args


@dataclass
class ManagedApp:
    job: Any
    process: Any
    pid: int
    log: Path

    @classmethod
    def launch(cls, command: str, ctx: ExecutionContext) -> ManagedApp:
        import msvcrt
        import win32con
        import win32job
        import win32process

        ident = uuid4().hex
        log = ctx.session_dir / f"app-{ident}.log"
        ctx.session_dir.mkdir(parents=True, exist_ok=True)
        job = win32job.CreateJobObject(None, f"Local\\chatcode-{ident}")
        try:
            limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
            with log.open("xb") as output, open(os.devnull, "rb") as empty:
                info = win32process.STARTUPINFO()
                info.dwFlags = win32con.STARTF_USESTDHANDLES
                info.hStdOutput = info.hStdError = msvcrt.get_osfhandle(output.fileno())
                info.hStdInput = msvcrt.get_osfhandle(empty.fileno())
                os.set_inheritable(output.fileno(), True)
                os.set_inheritable(empty.fileno(), True)
                argv = powershell_args(command, ctx.default_shell)
                proc, thread, pid, _ = win32process.CreateProcess(
                    argv[0], subprocess.list2cmdline(argv), None, None, True,
                    win32con.CREATE_SUSPENDED | win32con.CREATE_NO_WINDOW, None, str(ctx.cwd), info)
            # Assign before resuming so even an immediately spawned server belongs to this job.
            try:
                win32job.AssignProcessToJobObject(job, proc)
                win32process.ResumeThread(thread)
            except BaseException:
                win32process.TerminateProcess(proc, 1)
                proc.Close()
                raise
            finally:
                thread.Close()
        except BaseException:
            job.Close()
            raise
        return cls(job, proc, pid, log)

    def status(self) -> str:
        import win32job
        import win32process

        active = win32job.QueryInformationJobObject(self.job, win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]
        state = f"{active} active process(es)" if active else f"exited ({win32process.GetExitCodeProcess(self.process)})"
        with self.log.open("rb") as stream:
            length = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, length - 4000))
            tail = stream.read().decode("utf-8", errors="replace")
        return f"PID {self.pid}, {state}. Log: {self.log}\n{tail}"

    def close(self) -> None:
        import win32api
        import win32con
        import win32event
        import win32job

        # Job accounting can reach zero while terminated processes still hold sockets and files.
        with ExitStack() as cleanup:
            cleanup.callback(self.process.Close)
            cleanup.callback(self.job.Close)  # kill-on-close also covers interruption during shutdown
            handles = []
            for pid in win32job.QueryInformationJobObject(self.job, win32job.JobObjectBasicProcessIdList):
                try:
                    handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
                except OSError as exc:
                    if exc.winerror == 87:  # exited between the snapshot and OpenProcess
                        continue
                    raise
                cleanup.callback(handle.Close)
                handles.append(handle)
            win32job.TerminateJobObject(self.job, 1)
            deadline = time.monotonic() + 5
            for handle in handles:
                timeout_ms = max(0, int(1000 * (deadline - time.monotonic())))
                if win32event.WaitForSingleObject(handle, timeout_ms) == win32event.WAIT_TIMEOUT:
                    raise TimeoutError("The test app is still stopping.")


def close_test_apps(ctx: ExecutionContext) -> None:
    with ExitStack() as cleanup:
        for app in ctx.test_apps.values():
            cleanup.callback(app.close)
        ctx.test_apps.clear()


def start_app(args: dict, ctx: ExecutionContext) -> ToolExecutionOutput:
    if sys.platform != "win32":
        return fail("Managed apps require Windows.")
    try:
        name = get_str(args, "name", required=True)
        command = get_str(args, "command", required=True)
        if name in ctx.test_apps:
            return fail(f"A test app named {name} already exists. Check its status or stop it first.")
        app = ManagedApp.launch(command, ctx)
        ctx.test_apps[name] = app
        return ToolExecutionOutput(True, f"Started {name} (PowerShell PID {app.pid}). Log: {app.log}")
    except (ValueError, OSError) as exc:
        return fail(str(exc))


def app_status(args: dict, ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        name = get_str(args, "name")
        if not name:
            return ToolExecutionOutput(True, "Test apps: " + (", ".join(ctx.test_apps) or "(none)"))
        app = ctx.test_apps.get(name)
        return ToolExecutionOutput(True, app.status()) if app else fail(f"No test app named {name} in this session.")
    except (ValueError, OSError) as exc:
        return fail(str(exc))


def stop_app(args: dict, ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        name = get_str(args, "name", required=True)
        app = ctx.test_apps.pop(name, None)
        if not app:
            return fail(f"No test app named {name} in this session.")
        app.close()
        return ToolExecutionOutput(True, f"Stopped {name} and its child processes.")
    except (ValueError, OSError) as exc:
        return fail(str(exc))


APP_TOOLS = [
    ToolSpec("test_app_start", RiskLevel.EXEC, "Start a background PowerShell command in this folder.",
             {"name": "session-local name", "command": "PowerShell command"}, start_app),
    ToolSpec("test_app_status", RiskLevel.READ, "List managed apps, or read one app's state and recent output.",
             {"name": "optional app name"}, app_status),
    ToolSpec("test_app_stop", RiskLevel.EXEC, "Stop this session's named app and its descendants.",
             {"name": "app name"}, stop_app),
]

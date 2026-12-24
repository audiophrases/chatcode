"""Windows desktop window enumeration, focus/launch control, screenshots, and clipboard read."""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import ImageGrab

from .. import clipboard
from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from ..protocol import is_relay_prompt
from .common import fail, get_bool, get_str, resolve_windows_path
from .documents import handle_image_view

SW_RESTORE = 9
SW_MINIMIZE = 6
SW_MAXIMIZE = 3
WM_CLOSE = 0x0010
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_DPI_INITIALIZED = False


def _ensure_dpi_aware() -> None:
    """Enable per-monitor DPI awareness so GetWindowRect aligns with ImageGrab pixels."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.WinDLL("user32").SetProcessDPIAware()
        except Exception:
            pass


def _enum_desktop_windows() -> list[dict[str, Any]]:
    if sys.platform != "win32":
        return []
    _ensure_dpi_aware()

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    results: list[dict[str, Any]] = []

    def _proc_name(pid: int) -> str:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return "?"
        try:
            size = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(512)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return Path(buf.value).name
            return "?"
        finally:
            kernel32.CloseHandle(handle)

    @WNDENUMPROC
    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True

        pid_val = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        state = "minimized" if user32.IsIconic(hwnd) else ("maximized" if user32.IsZoomed(hwnd) else "normal")
        results.append(
            {
                "hwnd": int(hwnd),
                "pid": int(pid_val.value),
                "process": _proc_name(int(pid_val.value)),
                "title": title,
                "state": state,
                "bounds": (rect.left, rect.top, rect.right, rect.bottom),
            }
        )
        return True

    user32.EnumWindows(_callback, 0)
    return results


def _find_target_window(args: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    windows = _enum_desktop_windows()
    hwnd_arg = args.get("hwnd")
    title_match = get_str(args, "title_contains")

    if hwnd_arg is not None:
        try:
            target_hwnd = int(hwnd_arg)
        except (TypeError, ValueError):
            return None, "Argument 'hwnd' must be an integer."
        for w in windows:
            if w["hwnd"] == target_hwnd:
                return w, None
        return None, f"No visible window found with hwnd={target_hwnd}."

    if title_match:
        needle = title_match.lower()
        matches = [w for w in windows if needle in w["title"].lower() or needle in w["process"].lower()]
        if not matches:
            return None, f"No visible window matched '{title_match}'."
        return matches[0], None

    return None, "Provide either 'hwnd' or 'title_contains'."


def handle_win_windows_list(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        filter_text = get_str(args, "filter")
    except ValueError as exc:
        return fail(str(exc))

    windows = _enum_desktop_windows()
    if filter_text:
        needle = filter_text.lower()
        windows = [w for w in windows if needle in w["title"].lower() or needle in w["process"].lower()]

    if not windows:
        return ToolExecutionOutput(ok=True, output="No visible desktop windows matched.")

    lines = ["HWND        PID     State       Process                  Title"]
    for w in windows[:60]:
        lines.append(
            f"{str(w['hwnd']).ljust(10)}  {str(w['pid']).ljust(6)}  {w['state'].ljust(10)}  "
            f"{w['process'][:23].ljust(23)}  {w['title'][:70]}"
        )
    return ToolExecutionOutput(ok=True, output=f"Visible Windows ({len(windows)}):\n" + "\n".join(lines))


def handle_win_window_action(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    if sys.platform != "win32":
        return fail("Window management is only supported on Windows.")

    try:
        action = (get_str(args, "action", required=True) or "").lower()
    except ValueError as exc:
        return fail(str(exc))

    if action not in {"focus", "minimize", "maximize", "restore", "close"}:
        return fail("Argument 'action' must be one of: focus, minimize, maximize, restore, close.")

    target, err = _find_target_window(args)
    if err or target is None:
        return fail(err or "Window not found.")

    hwnd = wintypes.HWND(target["hwnd"])
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL

    if action == "focus":
        if target["state"] == "minimized":
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
    elif action == "minimize":
        user32.ShowWindow(hwnd, SW_MINIMIZE)
    elif action == "maximize":
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
    elif action == "restore":
        user32.ShowWindow(hwnd, SW_RESTORE)
    elif action == "close":
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    return ToolExecutionOutput(
        ok=True,
        output=f"Executed '{action}' on window [{target['hwnd']}] {target['process']} — {target['title']}",
    )


def handle_win_open(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        target = get_str(args, "target", required=True) or ""
        extra_args = get_str(args, "args")
        reveal = get_bool(args, "reveal_in_explorer", False)
    except ValueError as exc:
        return fail(str(exc))

    low = target.lower()
    if low.startswith("http://") or low.startswith("https://"):
        os.startfile(target)  # noqa: S606
        return ToolExecutionOutput(ok=True, output=f"Opened URL in default browser: {target}")

    resolved_exe = shutil.which(target)
    if resolved_exe and not reveal and not Path(target).exists():
        cmd = [resolved_exe]
        if extra_args:
            cmd.extend(extra_args.split())
        subprocess.Popen(cmd, cwd=str(ctx.cwd))
        return ToolExecutionOutput(ok=True, output=f"Launched application: {resolved_exe}")

    try:
        path = resolve_windows_path(target, ctx.cwd)
    except ValueError as exc:
        return fail(str(exc))

    if not path.exists():
        return fail(f"Target path or application not found: {target}")

    if reveal:
        subprocess.Popen(["explorer.exe", f"/select,{path}"])
        return ToolExecutionOutput(ok=True, output=f"Revealed in File Explorer: {path.as_posix()}")

    if extra_args and path.is_file():
        subprocess.Popen([str(path), *extra_args.split()], cwd=str(ctx.cwd))
        return ToolExecutionOutput(ok=True, output=f"Launched {path.as_posix()} with args: {extra_args}")

    os.startfile(str(path))  # noqa: S606
    return ToolExecutionOutput(ok=True, output=f"Opened in Windows: {path.as_posix()}")


def screen_bounds(all_screens: bool = False) -> tuple[int, int, int, int]:
    import win32api
    _ensure_dpi_aware()
    metric = win32api.GetSystemMetrics
    if all_screens:
        left, top = metric(76), metric(77)
        return left, top, left + metric(78), top + metric(79)
    return 0, 0, metric(0), metric(1)


def handle_win_screenshot(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    ctx.desktop_frame = None
    try:
        all_screens = get_bool(args, "all_screens", False)
        attach = get_bool(args, "attach", False)
    except ValueError as exc:
        return fail(str(exc))

    hwnd: int | None = None
    label = "all screens" if all_screens else "primary screen"

    if args.get("hwnd") is not None or args.get("title_contains"):
        win, err = _find_target_window(args)
        if err or win is None:
            return fail(err or "Target window not found.")
        if win["state"] == "minimized":
            return fail(f"Restore window '{win['title']}' before capturing it.")
        hwnd = win["hwnd"]
        label = f"window '{win['title']}'"

    bounds = None
    foreground = None
    try:
        _ensure_dpi_aware()
        if sys.platform == "win32":
            import win32gui
            bounds = tuple(win32gui.GetWindowRect(hwnd)) if hwnd is not None else screen_bounds(all_screens)
            foreground = win32gui.GetForegroundWindow()
        ctx.captures_dir.mkdir(parents=True, exist_ok=True)
        img = ImageGrab.grab(window=hwnd) if hwnd is not None else ImageGrab.grab(all_screens=all_screens)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        out_path = ctx.captures_dir / f"screen_{stamp}.png"
        img.save(out_path, format="PNG")
        if sys.platform == "win32":
            current = tuple(win32gui.GetWindowRect(hwnd)) if hwnd is not None else screen_bounds(all_screens)
            if bounds != current or img.size != (bounds[2] - bounds[0], bounds[3] - bounds[1]):
                bounds = None
            if foreground != win32gui.GetForegroundWindow():
                foreground = None
    except Exception as exc:
        return fail(f"Screenshot capture failed: {exc}")

    ctx.desktop_frame = {"bounds": bounds, "hwnd": hwnd, "all_screens": all_screens, "foreground": foreground}
    coordinates = (f"Input frame: {img.width}x{img.height}, screen bounds {bounds}. Use point=[x,y] fractions of this image (0..1)."
                   if bounds is not None else "Input frame geometry unavailable; take a full desktop screenshot for pointer input.")
    if attach:
        result = handle_image_view({"path": str(out_path)}, ctx)
        result.artifacts.insert(0, str(out_path))
        result.output = f"Captured {label} at {out_path.as_posix()}.\n{coordinates}\n{result.output}"
        return result
    return ToolExecutionOutput(
        ok=True,
        output=(
            f"Captured {label} ({img.width}x{img.height} px) -> {out_path.as_posix()}\n"
            f"{coordinates}\nPress [i] in the CLI to copy this PNG and paste it into your chat."
        ),
        artifacts=[str(out_path)],
    )


def handle_win_clipboard_get(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        text = clipboard.get_text()
    except clipboard.ClipboardError as exc:
        return fail(str(exc))

    if text is None:
        return ToolExecutionOutput(ok=True, output="(Clipboard currently has no Unicode text.)")
    if is_relay_prompt(text):
        return ToolExecutionOutput(
            ok=True,
            output="(Clipboard currently holds the relay protocol message itself; ask the user to copy the target text first if needed.)",
        )
    return ToolExecutionOutput(ok=True, output=text[:8000])


DESKTOP_TOOLS: list[ToolSpec] = [
    ToolSpec(
        name="win_windows_list",
        risk=RiskLevel.READ,
        description="List visible windows with handles, PIDs, states and titles.",
        parameters={"filter": "optional title/process substring"},
        handler=handle_win_windows_list,
    ),
    ToolSpec(
        name="win_window_action",
        risk=RiskLevel.DESKTOP,
        description="Control a window by handle or title.",
        parameters={
            "action": "focus|minimize|maximize|restore|close",
            "hwnd": "int (required without title_contains)",
            "title_contains": "title/process substring (required without hwnd)",
        },
        handler=handle_win_window_action,
    ),
    ToolSpec(
        name="win_open",
        risk=RiskLevel.DESKTOP,
        description="Launch an app or open a path or URL.",
        parameters={
            "target": "path|executable|URL",
            "args": "optional command-line string",
            "reveal_in_explorer": "bool=false",
        },
        handler=handle_win_open,
    ),
    ToolSpec(
        name="win_screenshot",
        risk=RiskLevel.DESKTOP,
        description="Save a PNG of the primary screen, all monitors, or one window.",
        parameters={
            "all_screens": "bool=false",
            "attach": "bool=false, send a JPEG preview to the chat",
            "hwnd": "optional window handle",
            "title_contains": "optional title substring",
        },
        handler=handle_win_screenshot,
    ),
    ToolSpec(
        name="win_clipboard_get",
        risk=RiskLevel.READ,
        description="Read non-relay clipboard text.",
        parameters={},
        handler=handle_win_clipboard_get,
    ),
]

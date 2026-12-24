"""Mouse and keyboard input using the existing desktop screenshot coordinate space."""

from __future__ import annotations

import ctypes
import math
import sys
import time
from ctypes import wintypes
from typing import Any

from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .common import fail, get_bool, get_str
from .desktop import _ensure_dpi_aware, handle_win_screenshot, screen_bounds


class _Mouse(ctypes.Structure):
    _fields_ = [('dx', wintypes.LONG), ('dy', wintypes.LONG), ('data', wintypes.DWORD),
                ('flags', wintypes.DWORD), ('time', wintypes.DWORD), ('extra', ctypes.c_size_t)]


class _Keyboard(ctypes.Structure):
    _fields_ = [('vk', wintypes.WORD), ('scan', wintypes.WORD), ('flags', wintypes.DWORD),
                ('time', wintypes.DWORD), ('extra', ctypes.c_size_t)]


class _InputData(ctypes.Union):
    _fields_ = [('mouse', _Mouse), ('keyboard', _Keyboard)]


class _Input(ctypes.Structure):
    _fields_ = [('kind', wintypes.DWORD), ('data', _InputData)]


_KEYS = {'CTRL': 0x11, 'ALT': 0x12, 'SHIFT': 0x10, 'WIN': 0x5B,
         'ENTER': 0x0D, 'TAB': 0x09, 'ESC': 0x1B, 'BACKSPACE': 0x08,
         'DELETE': 0x2E, 'INSERT': 0x2D, 'SPACE': 0x20, 'HOME': 0x24,
         'END': 0x23, 'PAGEUP': 0x21, 'PAGEDOWN': 0x22, 'LEFT': 0x25,
         'UP': 0x26, 'RIGHT': 0x27, 'DOWN': 0x28}
_KEYS.update({chr(i): i for i in range(48, 58)})
_KEYS.update({chr(i): i for i in range(65, 91)})
_KEYS.update({f'F{i}': 0x6F + i for i in range(1, 25)})
_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}


def _point(value: Any, bounds: tuple[int, int, int, int]) -> tuple[int, int]:
    if not isinstance(value, (list, tuple)) or len(value) != 2 or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1
            for v in value):
        raise ValueError('Provide point as [x, y] fractions between 0 and 1 of the latest screenshot.')
    left, top, right, bottom = bounds
    if right <= left or bottom <= top:
        raise ValueError('Screenshot has invalid bounds.')
    return left + round(value[0] * (right - left - 1)), top + round(value[1] * (bottom - top - 1))


def _mouse(flags: int, data: int = 0) -> _Input:
    return _Input(0, _InputData(mouse=_Mouse(0, 0, data & 0xFFFFFFFF, flags, 0, 0)))


def _key(vk: int, up: bool = False, scan: int = 0, unicode: bool = False) -> _Input:
    flags = (2 if up else 0) | (4 if unicode else (1 if vk in _EXTENDED else 0))
    return _Input(1, _InputData(keyboard=_Keyboard(vk, scan, flags, 0, 0)))


def _send(events: list[_Input]) -> None:
    if not events:
        return
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    send = user32.SendInput
    send.argtypes = [wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int]
    send.restype = wintypes.UINT
    buffer = (_Input * len(events))(*events)
    count = send(len(events), buffer, ctypes.sizeof(_Input))
    if count != len(events):
        # Release only keys/buttons that this call may have left pressed.
        releases = []
        for item in events[:count]:
            if item.kind == 1 and not (item.data.keyboard.flags & 2):
                k = item.data.keyboard
                releases.append(_key(k.vk, True, k.scan, bool(k.flags & 4)))
            elif item.kind == 0:
                for down, up in ((2, 4), (8, 16)):
                    if item.data.mouse.flags & down:
                        releases.append(_mouse(up))
        if releases:
            send(len(releases), (_Input * len(releases))(*releases), ctypes.sizeof(_Input))
        raise OSError(f'Windows accepted {count}/{len(events)} input events; action may be partial. Check the screen before retrying.')


def _keyboard_events(action: str, args: dict[str, Any]) -> list[_Input]:
    if action == 'type':
        text = get_str(args, 'text', required=True)
        if len(text) > 4000:
            raise ValueError('Type accepts at most 4000 characters.')
        raw = text.replace('\r\n', '\n').encode('utf-16-le')
        events = []
        for i in range(0, len(raw), 2):
            unit = int.from_bytes(raw[i:i + 2], 'little')
            if unit == 10:
                events.extend((_key(0x0D), _key(0x0D, True)))
            else:
                events.extend((_key(0, scan=unit, unicode=True), _key(0, True, unit, True)))
        return events
    keys = args.get('keys')
    if not isinstance(keys, list) or not 1 <= len(keys) <= 8 or any(
            not isinstance(key, str) or key.upper() not in _KEYS for key in keys):
        raise ValueError('keys must be a list such as ["CTRL", "A"] or ["ENTER"].')
    codes = [_KEYS[key.upper()] for key in keys]
    if len(set(codes)) != len(codes):
        raise ValueError('Repeated keys in one chord are not supported.')
    return [_key(vk) for vk in codes] + [_key(vk, True) for vk in reversed(codes)]


def _frame_bounds(frame: dict[str, Any]) -> tuple[int, int, int, int]:
    import win32gui
    hwnd = frame['hwnd']
    if hwnd:
        if not win32gui.IsWindow(hwnd) or win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):
            raise ValueError('Captured window is no longer visible. Take a new screenshot.')
        current = tuple(win32gui.GetWindowRect(hwnd))
    else:
        current = screen_bounds(frame['all_screens'])
    if frame['bounds'] is None or current != tuple(frame['bounds']):
        raise ValueError('Screenshot geometry is no longer reliable. Take a new desktop screenshot.')
    return current


def _target_point(point: tuple[int, int], hwnd: int | None) -> None:
    import win32api
    import win32gui
    # The virtual desktop rectangle can include empty space between monitors.
    if not win32api.MonitorFromPoint(point, 0):
        raise ValueError('Point is not on a connected monitor.')
    if hwnd:
        hit = win32gui.WindowFromPoint(point)
        if not hit or win32gui.GetAncestor(hit, 2) != win32gui.GetAncestor(hwnd, 2):
            raise ValueError('The target point is covered by another window. Take a fresh screenshot.')


def handle_win_input(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    if sys.platform != 'win32':
        return fail('Desktop input requires Windows.')
    try:
        action = get_str(args, 'action', required=True)
        attach = get_bool(args, 'attach', False)
        if action not in {'move', 'click', 'right_click', 'double_click', 'scroll', 'drag', 'type', 'keys'}:
            raise ValueError('Unknown input action.')
        import win32api
        import win32gui
        _ensure_dpi_aware()
        frame = ctx.desktop_frame
        hwnd = args.get('hwnd')
        if hwnd is not None:
            if isinstance(hwnd, bool) or not isinstance(hwnd, (str, int)):
                raise ValueError('hwnd must be a positive window handle.')
            hwnd = int(hwnd)
            if hwnd <= 0 or not win32gui.IsWindow(hwnd):
                raise ValueError('Target window is no longer available.')
        if action in {'type', 'keys'}:
            events = _keyboard_events(action, args)
            hwnd = hwnd or (frame and (frame['hwnd'] or frame['foreground']))
            if not hwnd or win32gui.GetForegroundWindow() != hwnd:
                raise ValueError('Target window is not foreground. Use win_window_action (action=focus, hwnd=target), then take a fresh screenshot.')
            _send(events)
        else:
            if not frame:
                raise ValueError('Take a win_screenshot before using pointer input.')
            bounds = _frame_bounds(frame)
            hwnd = hwnd or frame['hwnd']
            if frame['hwnd'] and hwnd != frame['hwnd']:
                raise ValueError('Target differs from the captured window.')
            point = _point(args.get('point'), bounds)
            _target_point(point, hwnd)
            end = None
            amount = None
            if action == 'drag':
                end = _point(args.get('to'), bounds)
                _target_point(end, hwnd)
            if action == 'scroll':
                amount = args.get('amount')
                if isinstance(amount, bool) or not isinstance(amount, int) or not 1 <= abs(amount) <= 20:
                    raise ValueError('Scroll amount must be a signed integer of 1 to 20 notches (negative is down).')
            win32api.SetCursorPos(point)
            if action in {'click', 'double_click', 'right_click'}:
                down, up = (8, 16) if action == 'right_click' else (2, 4)
                _send([_mouse(down), _mouse(up)] * (2 if action == 'double_click' else 1))
            elif action == 'scroll':
                _send([_mouse(0x800, amount * 120)])
            elif action == 'drag':
                _send([_mouse(2)])
                try:
                    for i in range(1, 13):
                        p = tuple(round(a + (b - a) * i / 12) for a, b in zip(point, end))
                        win32api.SetCursorPos(p)
                        time.sleep(0.015)
                finally:
                    _send([_mouse(4)])
        result = ToolExecutionOutput(True, f'Input action {action} sent. Verify the application response if needed.')
    except (ValueError, TypeError, OSError, ImportError) as exc:
        return fail(str(exc))
    except Exception as exc:
        return fail(f'Desktop input failed: {exc}. Check the screen before retrying.')
    if attach:
        time.sleep(0.25)
        capture = {'attach': True, 'all_screens': bool(frame and frame['all_screens'])}
        if hwnd and (not frame or frame['hwnd'] or action in {'type', 'keys'}):
            capture['hwnd'] = hwnd
        shot = handle_win_screenshot(capture, ctx)
        result.output += '\n' + (shot.output if shot.ok else 'Input sent, but screenshot failed: ' + shot.output)
        result.artifacts.extend(shot.artifacts)
        result.previews.extend(shot.previews)
    return result


WINDOWS_INPUT = ToolSpec('win_input', RiskLevel.DESKTOP, 'Send mouse or keyboard input. Points are fractions of the latest screenshot.',
    {'action': 'move|click|right_click|double_click|scroll|drag|type|keys',
     'point': '[x,y] fractions 0..1', 'to': 'drag destination [x,y]', 'amount': 'scroll notches, negative down',
     'text': 'literal text for type', 'keys': 'key chord, e.g. [CTRL,A]', 'hwnd': 'optional target window handle',
     'attach': 'bool=false; capture desktop after action'}, handle_win_input)

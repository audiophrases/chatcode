"""Desktop input regression tests; no real user input is injected."""

import ctypes
import sys

import pytest
from PIL import Image

from win_gemini_cli.models import ApprovalMode, ExecutionContext, ToolCall, ToolExecutionOutput
from win_gemini_cli.safety import assess_tool_call, trust_key
from win_gemini_cli.tools import get_tool_map
from win_gemini_cli.tools import desktop, windows_input as native


def test_coordinates_include_negative_monitor_origins_and_edges():
    bounds = (-1920, -100, 1920, 1080)
    assert native._point([0, 0], bounds) == (-1920, -100)
    assert native._point([1, 1], bounds) == (1919, 1079)
    assert native._point([0.5, 0.5], (0, 0, 1920, 1080)) == (960, 540)
    for value in (None, [True, 0], [-0.1, 0], [1, 1.1], [float('nan'), 0], ['1', 0]):
        with pytest.raises(ValueError):
            native._point(value, bounds)


def test_keyboard_encoding_and_release_order():
    chord = native._keyboard_events('keys', {'keys': ['CTRL', 'A']})
    assert [(e.data.keyboard.vk, e.data.keyboard.flags) for e in chord] == [(17, 0), (65, 0), (65, 2), (17, 2)]
    typed = native._keyboard_events('type', {'text': 'é😀\n'})
    assert [e.data.keyboard.scan for e in typed if e.data.keyboard.flags == 4] == [0xE9, 0xD83D, 0xDE00]
    assert typed[-2].data.keyboard.vk == 13
    with pytest.raises(ValueError):
        native._keyboard_events('keys', {'keys': ['CTRL', 'CTRL']})
    with pytest.raises(ValueError):
        native._keyboard_events('keys', {'keys': ['NO_SUCH_KEY']})


def test_inspection_trust_is_not_action_trust(tmp_path):
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path)
    tools = get_tool_map()
    read = ToolCall('r', 'win_ui', {'action': 'list'})
    mutate = ToolCall('m', 'win_ui', {'action': 'set_toggle'})
    assert not assess_tool_call(read, tools['win_ui'], ApprovalMode.TIERED, set(), ctx).requires_prompt
    assert assess_tool_call(mutate, tools['win_ui'], ApprovalMode.TIERED, {trust_key(read)}, ctx).requires_prompt
    plain = ToolCall('p', 'win_input', {'action': 'click'})
    share = ToolCall('s', 'win_input', {'action': 'click', 'attach': True})
    assert trust_key(plain) != trust_key(share)
    assert assess_tool_call(share, tools['win_input'], ApprovalMode.AUTO_SAFE, {trust_key(plain)}, ctx).requires_prompt


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows API')
def test_input_abi_and_scoped_pointer_and_keyboard(tmp_path, monkeypatch):
    import win32api
    import win32gui
    assert ctypes.sizeof(native._Input) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path)
    sent, moved = [], []
    monkeypatch.setattr(native, '_ensure_dpi_aware', lambda: None)
    monkeypatch.setattr(native, '_send', lambda events: sent.extend(events))
    monkeypatch.setattr(win32api, 'SetCursorPos', moved.append)
    monkeypatch.setattr(win32api, 'MonitorFromPoint', lambda *_: 1)
    monkeypatch.setattr(win32gui, 'IsWindow', lambda *_: True)
    monkeypatch.setattr(win32gui, 'IsWindowVisible', lambda *_: True)
    monkeypatch.setattr(win32gui, 'IsIconic', lambda *_: False)
    monkeypatch.setattr(win32gui, 'GetWindowRect', lambda *_: (100, 200, 300, 400))
    monkeypatch.setattr(win32gui, 'WindowFromPoint', lambda *_: 42)
    monkeypatch.setattr(win32gui, 'GetAncestor', lambda hwnd, *_: hwnd)
    monkeypatch.setattr(win32gui, 'GetForegroundWindow', lambda: 42)
    assert not native.handle_win_input({'action': 'click', 'point': [0.5, 0.5]}, ctx).ok
    ctx.desktop_frame = {'bounds': (100, 200, 300, 400), 'hwnd': 42, 'all_screens': False, 'foreground': 42}
    result = native.handle_win_input({'action': 'click', 'point': [0.5, 0.5]}, ctx)
    assert result.ok, result.output
    assert moved == [(200, 300)]
    assert [e.data.mouse.flags for e in sent] == [2, 4]
    sent.clear()
    monkeypatch.setattr(win32gui, 'WindowFromPoint', lambda *_: 99)
    assert not native.handle_win_input({'action': 'click', 'point': [0.5, 0.5]}, ctx).ok
    assert not sent
    assert native.handle_win_input({'action': 'keys', 'keys': ['TAB']}, ctx).ok
    sent.clear()
    monkeypatch.setattr(win32gui, 'GetForegroundWindow', lambda: 99)
    assert not native.handle_win_input({'action': 'keys', 'keys': ['TAB']}, ctx).ok
    assert not sent
    monkeypatch.setattr(win32gui, 'GetWindowRect', lambda *_: (101, 200, 301, 400))
    assert not native.handle_win_input({'action': 'click', 'point': [0.5, 0.5]}, ctx).ok


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows API')
def test_capture_records_original_geometry_and_preview(tmp_path, monkeypatch):
    import win32gui
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(desktop, '_ensure_dpi_aware', lambda: None)
    monkeypatch.setattr(desktop, 'screen_bounds', lambda *_: (0, 0, 2560, 1440))
    monkeypatch.setattr(win32gui, 'GetForegroundWindow', lambda: 42)
    monkeypatch.setattr(desktop.ImageGrab, 'grab', lambda **_: Image.new('RGB', (2560, 1440)))
    result = desktop.handle_win_screenshot({'attach': True}, ctx)
    assert result.ok, result.output
    assert ctx.desktop_frame['bounds'] == (0, 0, 2560, 1440)
    assert ctx.desktop_frame['foreground'] == 42
    assert '2560x1440' in result.output
    with Image.open(result.previews[0]) as preview:
        assert preview.size == (2048, 1152)
    assert native._point([0.5, 0.5], ctx.desktop_frame['bounds']) == (1280, 720)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows API')
def test_keyboard_attachment_remains_scoped_to_target(tmp_path, monkeypatch):
    import win32gui
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(native, '_ensure_dpi_aware', lambda: None)
    monkeypatch.setattr(native, '_send', lambda _: None)
    monkeypatch.setattr(native.time, 'sleep', lambda _: None)
    monkeypatch.setattr(win32gui, 'IsWindow', lambda *_: True)
    monkeypatch.setattr(win32gui, 'GetForegroundWindow', lambda: 42)
    captured = []
    def capture(args, ctx):
        captured.append(args)
        return ToolExecutionOutput(True, 'capture', previews=['test.jpg'])
    monkeypatch.setattr(native, 'handle_win_screenshot', capture)
    result = native.handle_win_input({'action': 'keys', 'keys': ['TAB'], 'hwnd': 42, 'attach': True}, ctx)
    assert result.ok and result.previews == ['test.jpg']
    assert captured == [{'attach': True, 'all_screens': False, 'hwnd': 42}]

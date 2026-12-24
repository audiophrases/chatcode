import re
import socket
import sys
import time

import pytest
from PIL import Image

from win_gemini_cli.models import ApprovalMode, ExecutionContext, ToolCall
from win_gemini_cli.runner import RelayRunner
from win_gemini_cli.tools.test_app import close_test_apps


def wait_for(check, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    pytest.fail("Test app did not become ready.")


@pytest.fixture
def relay(tmp_path):
    ctx = ExecutionContext(tmp_path, tmp_path / "captures", tmp_path / "logs", test_loop=True)
    runner = RelayRunner(ctx, ApprovalMode.AUTO)

    def run(tool, **args):
        return runner.execute_batch([ToolCall("test", tool, args)], confirm_fn=lambda *_: pytest.fail("unexpected approval"))[0]

    try:
        yield run
    finally:
        close_test_apps(ctx)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows test app management")
def test_fix_and_retest_two_browser_users(relay, tmp_path):
    (tmp_path / "serve.py").write_text(
        "from http.server import HTTPServer, SimpleHTTPRequestHandler\n"
        "server = HTTPServer(('127.0.0.1', 0), SimpleHTTPRequestHandler)\n"
        "print('PORT', server.server_port, flush=True)\nserver.serve_forever()")
    (tmp_path / "index.html").write_text("""<body style="background:red">
      <label>Name <input id="name"></label><button>Save</button><output></output>
      <script>
        const out = document.querySelector('output');
        out.textContent = localStorage.name || 'Guest';
        document.querySelector('button').onclick = () => {
          out.textContent = localStorage.name = document.querySelector('input').value;
        };
      </script>""")
    python = sys.executable.replace("'", "''")
    command = f"& '{python}' -u serve.py"
    started = relay("test_app_start", name="web", command=command)
    assert started.status == "ok", started.output
    assert relay("test_app_start", name="web", command=command).status == "error"
    port = wait_for(lambda: re.search(r"PORT (\d+)", relay("test_app_status", name="web").output))[1]
    url = f"http://127.0.0.1:{port}/"
    steps = [
        {"user": "Alice", "action": "fill", "selector": "input", "value": "Alice"},
        {"user": "Alice", "action": "click", "selector": "button"},
        {"user": "Bob", "action": "expect_text", "selector": "output", "text": "Guest"},
        {"user": "Alice", "action": "goto", "path": "/"},
        {"user": "Alice", "action": "expect_text", "selector": "output", "text": "Alice"},
        {"user": "Alice", "action": "expect_css", "selector": "body", "property": "background-color", "value": "rgb(0, 128, 0)"},
    ]
    failed = relay("playwright_test", url=url, steps=steps)
    assert failed.status == "error" and "Step 6" in failed.output, failed.output
    with Image.open(failed.previews[0]) as before:
        assert before.getpixel((640, 360))[0] > 245
    edit = relay("fs_edit", path="index.html", old_text="background:red", new_text="background:green")
    assert edit.status == "ok", edit.output
    passed = relay("playwright_test", url=url, steps=steps)
    assert passed.status == "ok" and passed.previews != failed.previews, passed.output
    with Image.open(passed.previews[0]) as after:
        assert 125 <= after.getpixel((640, 360))[1] <= 131
    assert relay("test_app_stop", name="web").status == "ok"
    with socket.socket() as check:
        assert check.connect_ex(("127.0.0.1", int(port))) != 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows UI Automation")
def test_native_controls_are_scoped_to_the_test_window(relay, tmp_path):
    (tmp_path / "form.ps1").write_text("""
        Add-Type -AssemblyName PresentationFramework
        $form = New-Object Windows.Window
        $form.Title = 'ChatCode test fixture'
        $form.ShowInTaskbar = $false
        $form.ShowActivated = $false
        $form.Opacity = 0
        $panel = New-Object Windows.Controls.StackPanel
        $field = New-Object Windows.Controls.TextBox
        [Windows.Automation.AutomationProperties]::SetAutomationId($field, 'entry')
        $button = New-Object Windows.Controls.Button
        $button.Content = 'Save entry'
        $button.Add_Click({ [IO.File]::WriteAllText((Join-Path $PWD 'result.txt'), $field.Text) })
        $check = New-Object Windows.Controls.CheckBox
        $check.Content = 'Test checkbox'
        [Windows.Automation.AutomationProperties]::SetAutomationId($check, 'test_check')
        $panel.Children.Add($field)
        $panel.Children.Add($button)
        $panel.Children.Add($check)
        $form.Content = $panel
        $form.Add_Loaded({
            $handle = (New-Object Windows.Interop.WindowInteropHelper($form)).Handle
            [IO.File]::WriteAllText((Join-Path $PWD 'hwnd.txt'), $handle.ToString())
        })
        $form.ShowDialog()
    """)
    started = relay("test_app_start", name="form", command="powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File ./form.ps1")
    assert started.status == "ok", started.output
    handle_file = tmp_path / "hwnd.txt"
    hwnd = wait_for(lambda: handle_file.exists() and handle_file.read_text())
    listing = relay("win_ui", hwnd=hwnd, action="list")
    assert listing.status == "ok" and "Save entry" in listing.output, listing.output
    import json
    controls = json.loads(listing.output)['controls']
    check = next(c for c in controls if c['id'] == 'test_check')
    assert check['toggle'] == 'Off' and 'set_toggle' in check['actions']
    for desired in (True, True, False):
        result = relay('win_ui', hwnd=hwnd, action='set_toggle', id='test_check', checked=desired)
        assert result.status == 'ok', result.output
        state = json.loads(result.output)
        assert state['after'] == ('On' if desired else 'Off')
    shot = relay("win_screenshot", hwnd=hwnd, attach=True)
    assert shot.status == "ok" and shot.previews, shot.output
    value = "O'Brien $test"
    changed = relay("win_ui", hwnd=hwnd, action="set_value", id="entry", value=value)
    assert changed.status == "ok", changed.output
    clicked = relay("win_ui", hwnd=hwnd, action="invoke", name="Save entry")
    assert clicked.status == "ok", clicked.output
    saved = tmp_path / "result.txt"
    assert wait_for(lambda: saved.exists() and saved.read_text()) == value

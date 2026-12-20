"""End-to-end tests for CLI manual mode, ClipboardRelayState, and web_fetch."""

import http.server
import os
import threading
from pathlib import Path

from win_gemini_cli import cli, clipboard
from win_gemini_cli.models import ExecutionContext
from win_gemini_cli.tools.web import handle_web_fetch


def test_tool_calls_run_without_asking_by_default():
    assert cli.build_arg_parser().parse_args([]).mode == "auto"
    assert cli.build_arg_parser().parse_args(["--mode", "auto-guarded"]).mode == "auto-guarded"
    assert cli.build_arg_parser().parse_args(["--mode", "tiered"]).mode == "tiered"


def test_clipboard_sequence_number_is_nonnegative():
    seq = clipboard.get_sequence_number()
    assert isinstance(seq, int)
    assert seq >= 0


def test_clipboard_relay_state_ignores_outbound_and_duplicates(monkeypatch):
    store = {"seq": 10, "text": ""}

    def fake_seq():
        return store["seq"]

    def fake_get():
        return store["text"]

    def fake_set(val: str):
        store["seq"] += 1
        store["text"] = val

    monkeypatch.setattr(clipboard, "get_sequence_number", fake_seq)
    monkeypatch.setattr(clipboard, "get_text", fake_get)
    monkeypatch.setattr(clipboard, "set_text", fake_set)

    state = clipboard.ClipboardRelayState()
    state.publish_outbound("OUTBOUND_PROMPT")
    assert state.poll_new_text() is None

    # Simulate user copying from Chrome
    store["seq"] += 1
    store["text"] = '{"tool_calls": [{"tool": "win_system_info"}]}'
    first = state.poll_new_text()
    assert first == store["text"]
    state.mark_processed(first)

    # Even if sequence bumps again with exact same payload, seen_inbound_hashes blocks replay
    store["seq"] += 1
    assert state.poll_new_text() is None


def test_web_fetch_local_html_and_json(tmp_path: Path):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/json":
                body = b'{"status":"ok","items":[1,2]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b"<html><body><h1>Hello Neon</h1><script>evil()</script><p>Body text</p></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ctx = ExecutionContext(cwd=tmp_path, captures_dir=tmp_path, session_dir=tmp_path)
        html_res = handle_web_fetch({"url": f"http://127.0.0.1:{port}/"}, ctx)
        assert html_res.ok
        assert "Hello Neon" in html_res.output
        assert "evil()" not in html_res.output

        json_res = handle_web_fetch({"url": f"http://127.0.0.1:{port}/json"}, ctx)
        assert json_res.ok
        assert '"status": "ok"' in json_res.output
    finally:
        server.shutdown()
        server.server_close()


def test_cli_manual_paste_end_to_end(tmp_path: Path, monkeypatch):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    data_dir = tmp_path / "appdata"
    (repo_dir / "hello.txt").write_text("win-gemini-ok", encoding="utf-8")
    published: list[str] = []

    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(data_dir))
    monkeypatch.setattr(clipboard, "set_text", lambda text: published.append(text))
    monkeypatch.setattr(clipboard, "get_sequence_number", lambda: 1)

    pasted_payload = '{"protocol": "chatcode-relay/v1", "tool_calls": [{"id": "t1", "tool": "fs_read", "args": {"path": "hello.txt"}}]}'
    inputs = iter(["m", pasted_payload, "END", "q"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))

    rc = cli.main(["--cwd", str(repo_dir), "--manual", "--no-clipboard-init", "--no-bridge"])
    assert rc == 0
    assert len(published) == 1
    assert "win-gemini-ok" in published[0]
    assert "[WINDOWS TOOL RESULT | chatcode-relay/v1]" in published[0]
    assert not (repo_dir / ".relay_logs").exists()
    assert (data_dir / "logs").is_dir()


def test_session_startup_prunes_expired_overflow_logs(tmp_path: Path, monkeypatch):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    data_dir = tmp_path / "appdata"
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True)

    stale_spill = logs_dir / "tool_output_c1_fs_read_20200101_000000_deadbeef.txt"
    stale_spill.write_text("expired overflow", encoding="utf-8")
    os.utime(stale_spill, (1_500_000_000.0, 1_500_000_000.0))

    old_jsonl = logs_dir / "relay_20200101_000000.jsonl"
    old_jsonl.write_text('{"event":"audit"}\n', encoding="utf-8")
    os.utime(old_jsonl, (1_500_000_000.0, 1_500_000_000.0))

    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(data_dir))
    monkeypatch.setattr(clipboard, "get_sequence_number", lambda: 1)
    inputs = iter(["q"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))

    rc = cli.main(["--cwd", str(repo_dir), "--manual", "--no-clipboard-init", "--no-bridge"])
    assert rc == 0
    assert not stale_spill.exists()
    assert old_jsonl.exists()


def test_self_update_dispatches_inline_or_detached(tmp_path: Path, monkeypatch):
    source_dir = tmp_path / "src_repo"
    source_dir.mkdir()
    (source_dir / "install.bat").write_text("@echo off\n", encoding="utf-8")

    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    (data_dir / "source_dir.txt").write_text(str(source_dir), encoding="utf-8")
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(data_dir))

    ran: list[list[str]] = []

    class DummyProc:
        returncode = 0

    monkeypatch.setattr(cli, "_is_running_from_uv_tool_env", lambda: False)
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **_kw: ran.append(cmd) or DummyProc())
    assert cli.main(["--update"]) == 0
    assert ran and "--update" in ran[0]

    popens: list[list[str]] = []
    monkeypatch.setattr(cli, "_is_running_from_uv_tool_env", lambda: True)
    monkeypatch.setattr(cli.subprocess, "Popen", lambda cmd, **_kw: popens.append(cmd))
    assert cli.main(["--update"]) == 0
    assert popens and "start" in popens[0]

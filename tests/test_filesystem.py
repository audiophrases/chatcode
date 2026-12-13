"""Tests for filesystem tools."""

from pathlib import Path

from win_gemini_cli.models import ExecutionContext
from win_gemini_cli.tools.filesystem import (
    handle_fs_edit,
    handle_fs_find,
    handle_fs_list,
    handle_fs_manage,
    handle_fs_read,
    handle_fs_search,
    handle_fs_write,
)


def _ctx(tmp_path: Path) -> ExecutionContext:
    return ExecutionContext(
        cwd=tmp_path,
        captures_dir=tmp_path / ".relay_captures",
        session_dir=tmp_path / ".relay_logs",
    )


def test_filesystem_crud_search_and_find(tmp_path: Path):
    ctx = _ctx(tmp_path)

    w = handle_fs_write({"path": "sub/hello.py", "content": "def greet():\n    return 'hello'\n"}, ctx)
    assert w.ok

    r = handle_fs_read({"path": "sub/hello.py", "start_line": 1, "end_line": 5}, ctx)
    assert r.ok
    assert "1: def greet():" in r.output

    e = handle_fs_edit({"path": "sub/hello.py", "old_text": "'hello'", "new_text": "'neon'"}, ctx)
    assert e.ok
    assert "-    return 'hello'" in e.output
    assert "+    return 'neon'" in e.output

    s = handle_fs_search({"path": ".", "query": "neon"}, ctx)
    assert s.ok
    assert "sub/hello.py:2:" in s.output

    f = handle_fs_find({"path": ".", "pattern": "*.py", "kind": "file"}, ctx)
    assert f.ok
    assert "sub/hello.py" in f.output

    ls = handle_fs_list({"path": "sub"}, ctx)
    assert ls.ok
    assert "hello.py" in ls.output


def test_fs_edit_requires_unique_match_unless_replace_all(tmp_path: Path):
    ctx = _ctx(tmp_path)
    (tmp_path / "dup.txt").write_text("foo\nfoo\n", encoding="utf-8")

    err = handle_fs_edit({"path": "dup.txt", "old_text": "foo", "new_text": "bar"}, ctx)
    assert not err.ok
    assert "matched 2 occurrences" in err.output

    ok = handle_fs_edit({"path": "dup.txt", "old_text": "foo", "new_text": "bar", "replace_all": True}, ctx)
    assert ok.ok
    assert (tmp_path / "dup.txt").read_text(encoding="utf-8") == "bar\nbar\n"


def test_fs_manage_copy_move_delete_and_control_char_guard(tmp_path: Path):
    ctx = _ctx(tmp_path)
    (tmp_path / "a.txt").write_text("data", encoding="utf-8")

    mk = handle_fs_manage({"action": "mkdir", "source": "folder"}, ctx)
    assert mk.ok
    assert (tmp_path / "folder").is_dir()

    cp = handle_fs_manage({"action": "copy", "source": "a.txt", "destination": "folder/b.txt"}, ctx)
    assert cp.ok
    assert (tmp_path / "folder" / "b.txt").exists()

    mv = handle_fs_manage({"action": "move", "source": "folder/b.txt", "destination": "folder/c.txt"}, ctx)
    assert mv.ok
    assert (tmp_path / "folder" / "c.txt").exists()

    rm = handle_fs_manage({"action": "delete", "source": "folder/c.txt", "permanent": True}, ctx)
    assert rm.ok
    assert not (tmp_path / "folder" / "c.txt").exists()

    bad = handle_fs_read({"path": "C:\new_folder\file.txt"}, ctx)
    assert not bad.ok
    assert "control character" in bad.output.lower()


def test_binary_file_rejected_by_fs_read(tmp_path: Path):
    ctx = _ctx(tmp_path)
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
    res = handle_fs_read({"path": "bin.dat"}, ctx)
    assert not res.ok
    assert "binary" in res.output.lower()


def test_fs_edit_matches_and_keeps_windows_line_breaks(tmp_path: Path):
    # A chat writes line breaks as LF and fs_read shows lines without them, but files made on Windows use CRLF.
    ctx = _ctx(tmp_path)
    css = tmp_path / "style.css"
    css.write_bytes(b"#review span { display: none; }\r\n#review.blunder span { display: inline; }\r\n"
                    b".controls { opacity: 1; }\r\n")

    edit = handle_fs_edit({
        "path": "style.css",
        "old_text": "#review span { display: none; }\n#review.blunder span { display: inline; }",
        "new_text": "#review span { display: none; }\n#review.blunder span { display: inline; }\n"
                    "#review.slip span { display: inline; }",
    }, ctx)
    assert edit.ok, edit.output
    assert "+#review.slip span { display: inline; }" in edit.output
    assert css.read_bytes() == (b"#review span { display: none; }\r\n#review.blunder span { display: inline; }\r\n"
                                b"#review.slip span { display: inline; }\r\n.controls { opacity: 1; }\r\n")

    # A one-line match whose replacement adds a line: the new line break is CRLF too.
    assert handle_fs_edit({"path": "style.css", "old_text": ".controls { opacity: 1; }",
                           "new_text": ".controls { opacity: 1; }\n.extra { }"}, ctx).ok
    assert css.read_bytes().endswith(b".controls { opacity: 1; }\r\n.extra { }\r\n")

    # A file an earlier edit left with one LF line among CRLF ones still matches.
    css.write_bytes(b"a {}\nb {}\r\nc {}\r\n")
    assert handle_fs_edit({"path": "style.css", "old_text": "a {}\nb {}\nc {}", "new_text": "abc {}"}, ctx).ok
    assert css.read_bytes() == b"abc {}\r\n"


def test_fs_edit_and_fs_write_leave_unix_line_breaks_alone(tmp_path: Path):
    ctx = _ctx(tmp_path)
    script = tmp_path / "run.sh"
    script.write_bytes(b"one\ntwo\n")
    assert handle_fs_edit({"path": "run.sh", "old_text": "one\ntwo", "new_text": "1\n2"}, ctx).ok
    assert script.read_bytes() == b"1\n2\n"
    assert handle_fs_write({"path": "run.sh", "content": "three\nfour\n"}, ctx).ok
    assert script.read_bytes() == b"three\nfour\n"
    assert handle_fs_write({"path": "new.txt", "content": "a\nb\n"}, ctx).ok
    assert (tmp_path / "new.txt").read_bytes() == b"a\nb\n"


def test_fs_write_keeps_the_windows_line_breaks_of_a_file_it_replaces_or_appends_to(tmp_path: Path):
    ctx = _ctx(tmp_path)
    notes = tmp_path / "notes.txt"
    notes.write_bytes(b"old\r\nfile\r\n")
    assert handle_fs_write({"path": "notes.txt", "content": "new\ncontent\n"}, ctx).ok
    assert notes.read_bytes() == b"new\r\ncontent\r\n"
    assert handle_fs_write({"path": "notes.txt", "content": "more\n", "append": True}, ctx).ok
    assert notes.read_bytes() == b"new\r\ncontent\r\nmore\r\n"


def test_search_context_merges_overlaps_and_counts_only_hits(tmp_path):
    for name in ("a.py", "b.js"):
        (tmp_path / name).write_text("before\nhit\nmiddle\nhit\nafter")
    args = {"query": "hit", "context_lines": 1, "glob": "*.py"}
    result = handle_fs_search(args, _ctx(tmp_path))
    assert result.ok and "2 match(es)" in result.output and "b.js" not in result.output
    assert result.output.count("middle") == 1 and result.output.count("> a.py:") == 2
    assert "a.py:1: before" in result.output and "a.py:5: after" in result.output
    assert not handle_fs_search({**args, "context_lines": "invalid"}, _ctx(tmp_path)).ok

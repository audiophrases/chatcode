"""Tests for the record of each folder's last conversation."""

from __future__ import annotations

import json
import os
from pathlib import Path

from win_gemini_cli import chat_targets, last_chats
from win_gemini_cli.last_chats import LastChat, conversation_url, same_page

GEMINI, CHATGPT, CLAUDE = (chat_targets.BUILT_IN[key] for key in ("gemini", "chatgpt", "claude"))


def test_only_a_conversation_with_an_address_of_its_own_counts():
    assert conversation_url(GEMINI, "/app/abc123") == "https://gemini.google.com/app/abc123"
    assert conversation_url(GEMINI, "/u/1/app/abc123") == "https://gemini.google.com/u/1/app/abc123"
    for blank in ("/app", "/app/", "/u/1/app", None, "", "https://gemini.google.com/app/x"):
        assert conversation_url(GEMINI, blank) is None, blank
    assert conversation_url(CHATGPT, "https://chatgpt.com/c/old#end") == "https://chatgpt.com/c/old"
    assert conversation_url(CHATGPT, "https://chatgpt.com/c/old?model=x") == "https://chatgpt.com/c/old?model=x"
    assert conversation_url(CHATGPT, "https://chatgpt.com/") is None  # the new-chat page
    assert conversation_url(CLAUDE, "https://claude.ai/new") is None
    assert conversation_url(CLAUDE, "https://claude.ai/chat/1") == "https://claude.ai/chat/1"
    assert conversation_url(CHATGPT, "https://claude.ai/chat/1") is None  # another site
    custom = chat_targets.parse_target({"target": "custom", "url": "https://chat.example.com/new"})
    assert conversation_url(custom, "https://chat.example.com/c/5") == "https://chat.example.com/c/5"
    assert conversation_url(chat_targets.BUILT_IN["clipboard"], "https://chatgpt.com/c/old") is None


def test_the_same_conversation_is_found_whatever_the_query_or_fragment():
    assert same_page("https://chatgpt.com/c/old", "https://chatgpt.com/c/old/?model=x#end")
    assert same_page("https://Gemini.google.com/app/abc", "https://gemini.google.com/app/abc?hl=en")
    assert not same_page("https://chatgpt.com/c/old", "https://chatgpt.com/c/new")
    assert not same_page("https://chatgpt.com/c/old", "https://chat.openai.com/c/old")
    assert not same_page("", "")


def test_each_folder_has_its_own_last_chat(tmp_path: Path):
    path = tmp_path / "data" / "last-chats.json"
    assert last_chats.load(path, tmp_path / "a") is None
    first = LastChat(GEMINI, "https://gemini.google.com/app/abc", "Neon chat", "a-1234", 1000.0)
    second = LastChat(CHATGPT, "https://chatgpt.com/c/old", "Old project chat", "b-5678", 2000.0)
    last_chats.save(path, tmp_path / "a", first)
    last_chats.save(path, tmp_path / "b", second)
    assert last_chats.load(path, tmp_path / "a") == first and last_chats.load(path, tmp_path / "b") == second
    assert first.chat_path == "/app/abc" and second.chat_path == "https://chatgpt.com/c/old"
    if os.name == "nt":
        assert last_chats.load(path, tmp_path / "A") == first  # Windows folders ignore case
    # A later chat replaces the folder's earlier one.
    newer = LastChat(CLAUDE, "https://claude.ai/chat/9", "Refactor", "a-1234", 3000.0)
    last_chats.save(path, tmp_path / "a", newer)
    assert last_chats.load(path, tmp_path / "a") == newer
    saved = json.loads(path.read_text(encoding="utf-8"))["folders"]
    assert len(saved) == 2 and saved[last_chats.folder_key(tmp_path / "a")]["folder"] == (tmp_path / "a").as_posix()
    assert not list(path.parent.glob("*.tmp"))


def test_only_the_most_recent_folders_are_kept(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(last_chats, "MAX_FOLDERS", 3)
    path = tmp_path / "last-chats.json"
    for n in range(4):
        last_chats.save(path, tmp_path / f"f{n}", LastChat(CHATGPT, f"https://chatgpt.com/c/{n}", at=1000.0 + n))
    assert last_chats.load(path, tmp_path / "f0") is None
    assert [last_chats.load(path, tmp_path / f"f{n}").url for n in (1, 2, 3)] == [
        "https://chatgpt.com/c/1", "https://chatgpt.com/c/2", "https://chatgpt.com/c/3"]


def test_damaged_records_are_ignored_and_saving_never_fails(tmp_path: Path):
    path = tmp_path / "last-chats.json"
    path.write_text("not json", encoding="utf-8")
    assert last_chats.load(path, tmp_path) is None
    entry = {"target": {"target": "chatgpt"}, "url": "https://chatgpt.com/c/old", "title": 5, "tag": None, "at": True}
    folders = {
        last_chats.folder_key(tmp_path / "ok"): entry,
        last_chats.folder_key(tmp_path / "unknown"): {**entry, "target": {"target": "nope"}},
        last_chats.folder_key(tmp_path / "password"): {**entry, "url": "https://me:secret@chatgpt.com/c/old"},
        last_chats.folder_key(tmp_path / "blank"): {**entry, "url": "https://chatgpt.com/"},
        last_chats.folder_key(tmp_path / "clipboard"): {**entry, "target": {"target": "clipboard"}},
        last_chats.folder_key(tmp_path / "list"): [],
    }
    path.write_text(json.dumps({"folders": folders}), encoding="utf-8")
    assert last_chats.load(path, tmp_path / "ok") == LastChat(CHATGPT, "https://chatgpt.com/c/old")
    for name in ("unknown", "password", "blank", "clipboard", "list"):
        assert last_chats.load(path, tmp_path / name) is None, name
    path.write_text("[]", encoding="utf-8")
    last_chats.save(path, tmp_path, LastChat(CHATGPT, "https://chatgpt.com/c/new"))  # replaces what it cannot read
    assert last_chats.load(path, tmp_path).url == "https://chatgpt.com/c/new"

    blocker = tmp_path / "not-a-folder"
    blocker.write_text("", encoding="utf-8")
    last_chats.save(blocker / "last-chats.json", tmp_path, LastChat(CHATGPT, "https://chatgpt.com/c/new"))

"""Tests for session tags and the registry of running chatcode terminals."""

from __future__ import annotations

import json
from pathlib import Path

from win_gemini_cli.sessions import COLORS, SessionRegistry, session_color, session_tag


def test_session_tag_is_readable_stable_and_unique_per_folder(tmp_path: Path):
    repo = tmp_path / "My Repo (v2)"
    tag = session_tag(repo)
    assert tag.startswith("my-repo-v2-") and len(tag) == len("my-repo-v2-") + 4
    assert session_tag(repo) == tag  # the same after a restart
    assert session_tag(tmp_path / "other") != tag
    assert session_tag(repo, taken={tag}) == f"{tag}-2"
    assert session_tag(repo, taken={tag, f"{tag}-2"}) == f"{tag}-3"
    assert session_tag(Path(tmp_path.anchor)).startswith("folder-")  # a drive root has no name
    assert len(session_tag(tmp_path / ("x" * 80))) <= 25


def test_running_terminals_see_each_other_until_they_exit(tmp_path: Path):
    first, second = SessionRegistry(tmp_path), SessionRegistry(tmp_path)
    try:
        a = first.register(tmp_path / "alpha", bridge_port=17337)
        b = second.register(tmp_path / "beta")
        assert first.others() == [b] and second.others() == [a]

        second.update(folder="D:/elsewhere", bridge_port=17338)  # what [c] and the bridge report
        (seen,) = first.others()
        assert seen.folder == "D:/elsewhere" and seen.bridge_port == 17338 and seen.tag == b.tag
    finally:
        second.close()
        second.close()  # idempotent
    assert first.others() == []
    assert len(list(tmp_path.glob("*.json"))) == 1
    first.close()
    assert list(tmp_path.glob("*.json")) == []


def test_each_terminal_has_a_color_that_lasts_and_differs_from_the_others(tmp_path: Path):
    assert session_color("repo-3f9a") == session_color("repo-3f9a") in COLORS
    taken = {session_color("repo-3f9a")}
    assert session_color("repo-3f9a", taken) not in taken
    assert session_color("repo-3f9a", COLORS) == session_color("repo-3f9a")  # every color taken: share one

    registries = [SessionRegistry(tmp_path / "reg") for _ in COLORS]
    try:
        infos = [registry.register(tmp_path / f"repo{n}") for n, registry in enumerate(registries)]
        assert sorted(info.color for info in infos) == sorted(COLORS)  # one color each while there are enough
        assert {other.color for other in registries[0].others()} == set(COLORS) - {infos[0].color}
    finally:
        for registry in registries:
            registry.close()
    # Alone, a folder's terminal gets the same color at every restart: its own, which others only borrow.
    again = SessionRegistry(tmp_path / "reg")
    try:
        assert again.register(tmp_path / "repo3").color == session_color(infos[3].tag)
    finally:
        again.close()


def test_a_second_terminal_in_the_same_folder_gets_its_own_tag(tmp_path: Path):
    first, second = SessionRegistry(tmp_path / "reg"), SessionRegistry(tmp_path / "reg")
    try:
        a = first.register(tmp_path / "repo")
        b = second.register(tmp_path / "repo")
        assert b.tag == f"{a.tag}-2"
    finally:
        first.close()
        second.close()


def test_files_left_by_terminals_that_exited_are_removed(tmp_path: Path):
    stale = tmp_path / "999-dead.json"
    stale.write_text(json.dumps({"tag": "gone-1234", "folder": "D:/gone", "pid": 999}), encoding="utf-8")
    garbage = tmp_path / "998-garbage.json"
    garbage.write_text("not json", encoding="utf-8")
    registry = SessionRegistry(tmp_path)
    try:
        info = registry.register(tmp_path / "repo")
        assert registry.others() == []
        assert not stale.exists() and not garbage.exists()
        assert info.tag != "gone-1234"
    finally:
        registry.close()


def test_a_registry_that_cannot_write_still_gives_a_tag(tmp_path: Path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("", encoding="utf-8")
    registry = SessionRegistry(blocker / "sessions")
    info = registry.register(tmp_path / "repo")
    assert info.tag == session_tag(tmp_path / "repo")
    registry.update(folder="D:/x")
    assert registry.others() == []
    registry.close()

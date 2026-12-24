"""Tests for Windows Explorer right-click context menu registration."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from win_gemini_cli import cli, context_menu


def test_build_launch_command_quotes_exe_and_percent_v():
    exe = Path(r"C:\Users\Admin\.local\bin\chatcode.exe")
    assert context_menu.build_launch_command(exe) == r'"C:\Users\Admin\.local\bin\chatcode.exe" --cwd "%V"'


def test_ensure_icon_file_creates_valid_ico(tmp_path: Path):
    ico = context_menu.ensure_icon_file(tmp_path)
    assert ico == tmp_path / "chatcode.ico"
    assert ico.is_file()
    data = ico.read_bytes()
    # ICO header starts with reserved=0 (2 bytes), type=1 (2 bytes)
    assert data[:4] == b"\x00\x00\x01\x00"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows registry only")
def test_install_and_uninstall_context_menu_with_mock_hive(tmp_path: Path, monkeypatch):
    import winreg

    fake_exe = tmp_path / "chatcode.exe"
    fake_exe.write_bytes(b"MZ")

    # Redirect HKCU to a temporary software key so real user settings stay untouched.
    test_root = r"Software\win-gemini-cli-test-context-menu"
    monkeypatch.setattr(
        context_menu,
        "_SHELL_PATHS",
        (
            rf"{test_root}\Directory\background\shell\chatcode",
            rf"{test_root}\Directory\shell\chatcode",
        ),
    )

    monkeypatch.setattr(context_menu, "_LAYERS_PATH", test_root)

    try:
        installed = context_menu.install_context_menu(tmp_path, exe_path=fake_exe)
        assert installed == fake_exe.resolve()

        for subkey in context_menu._SHELL_PATHS:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                label, _ = winreg.QueryValueEx(key, "")
                icon, _ = winreg.QueryValueEx(key, "Icon")
                assert label == context_menu.MENU_LABEL
                assert icon == str(tmp_path / "chatcode.ico")
                assert winreg.QueryValueEx(key, "HasLUAShield")[0] == ""
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{subkey}\command") as cmd_key:
                cmd, _ = winreg.QueryValueEx(cmd_key, "")
                assert cmd == f'"{fake_exe.resolve()}" --cwd "%V"'

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_root) as key:
            assert winreg.QueryValueEx(key, str(fake_exe.resolve()))[0] == "~ RUNASADMIN"
        assert context_menu.uninstall_context_menu(tmp_path) is True
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_root) as key:
            with pytest.raises(FileNotFoundError):
                winreg.QueryValueEx(key, str(fake_exe.resolve()))
        assert not (tmp_path / "chatcode.ico").exists()
        assert context_menu.uninstall_context_menu(tmp_path) is False
    finally:
        # Clean up test root hierarchy.
        for path in (
            rf"{test_root}\Directory\background\shell",
            rf"{test_root}\Directory\background",
            rf"{test_root}\Directory\shell",
            rf"{test_root}\Directory",
            test_root,
        ):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
            except FileNotFoundError:
                pass


def test_cli_install_and_uninstall_flags(tmp_path: Path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(context_menu, "install_context_menu", lambda data_dir: calls.append(f"install:{data_dir}") or Path("chatcode.exe"))
    monkeypatch.setattr(context_menu, "uninstall_context_menu", lambda data_dir: calls.append(f"uninstall:{data_dir}") or True)

    assert cli.main(["--install-context-menu"]) == 0
    assert cli.main(["--uninstall-context-menu"]) == 0
    assert calls == [f"install:{tmp_path.resolve()}", f"uninstall:{tmp_path.resolve()}"]

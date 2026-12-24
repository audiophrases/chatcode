from pathlib import Path
from types import SimpleNamespace

from win_gemini_cli.tools import shell
from win_gemini_cli.models import ExecutionContext
from win_gemini_cli.protocol import build_bootstrap_prompt


def test_discover_pwsh_without_path(tmp_path, monkeypatch):
    monkeypatch.setattr(shell.shutil, 'which', lambda name: None)
    for key in ('ProgramW6432', 'ProgramFiles', 'ProgramFiles(x86)'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('ProgramFiles', str(tmp_path))
    for version in ('7', '7.7.1', '7-preview'):
        executable = tmp_path / 'PowerShell' / version / 'pwsh.exe'
        executable.parent.mkdir(parents=True)
        executable.touch()
    expected = str(tmp_path / 'PowerShell' / '7.7.1' / 'pwsh.exe')
    assert shell.find_powershell_executable('auto') == expected
    assert shell.find_powershell_executable('pwsh') == expected
    assert shell.find_powershell_executable('powershell') == 'powershell.exe'


def test_fallback_to_legacy(monkeypatch):
    monkeypatch.setattr(shell.shutil, 'which', lambda name: 'legacy.exe' if name == 'powershell.exe' else None)
    monkeypatch.setattr(shell, '_installed_pwsh', lambda: None)
    assert shell.find_powershell_executable('auto') == 'legacy.exe'
    assert shell.find_powershell_executable('pwsh') == 'legacy.exe'


def test_path_preference(monkeypatch):
    monkeypatch.setattr(shell.shutil, 'which', lambda name: 'modern.exe' if name == 'pwsh' else None)
    assert shell.find_powershell_executable() == 'modern.exe'


def test_version_probe_and_cache(monkeypatch):
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(stdout='{"version":"7.7.1","edition":"Core"}')
    monkeypatch.setattr(shell.subprocess, 'run', run)
    shell.powershell_version.cache_clear()
    try:
        assert shell.powershell_label('pwsh.exe') == 'PowerShell 7.7.1 (Core)'
        assert shell.powershell_label('pwsh.exe') == 'PowerShell 7.7.1 (Core)'
        assert len(calls) == 1
    finally:
        shell.powershell_version.cache_clear()


def test_legacy_and_unknown_labels(monkeypatch):
    monkeypatch.setattr(shell, 'powershell_version', lambda exe: ('5.1.26100.1', 'Desktop'))
    assert shell.powershell_label('powershell.exe') == 'Windows PowerShell 5.1.26100.1 (Desktop)'
    monkeypatch.setattr(shell, 'powershell_version', lambda exe: ('', ''))
    assert 'version unknown' in shell.powershell_label('powershell.exe')


def test_bootstrap_and_reconnect_report_actual_shell(tmp_path, monkeypatch):
    ctx = ExecutionContext(cwd=tmp_path, captures_dir=tmp_path, session_dir=tmp_path)
    monkeypatch.setattr(shell, 'shell_environment', lambda preferred: 'Shell: PowerShell 7.7.1 (Core); administrator: yes')
    for relink in (False, True):
        text = build_bootstrap_prompt([], ctx, relink=relink)
        assert 'Shell: PowerShell 7.7.1 (Core); administrator: yes' in text
        assert 'with PowerShell (pwsh)' not in text


def test_command_label_matches_selected_executable(tmp_path, monkeypatch):
    ctx = ExecutionContext(cwd=tmp_path, captures_dir=tmp_path, session_dir=tmp_path)
    monkeypatch.setattr(shell, 'find_powershell_executable', lambda preferred: 'chosen.exe')
    monkeypatch.setattr(shell, 'powershell_label', lambda executable: 'PowerShell 7.7.1 (Core)')
    def execute(command, cwd, **kwargs):
        assert kwargs['executable'] == 'chosen.exe'
        return 0, 'hello', '', 10
    monkeypatch.setattr(shell, 'execute_powershell', execute)
    result = shell.handle_win_powershell({'command': 'Write-Output hello'}, ctx)
    assert result.ok
    assert result.output.startswith('shell: PowerShell 7.7.1 (Core)')

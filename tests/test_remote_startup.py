import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Task Scheduler')


def setup_scheduler(monkeypatch):
    from win_gemini_cli import remote_startup as startup
    service, folder = MagicMock(), MagicMock()
    monkeypatch.setattr(startup, 'scheduler', lambda: (service, folder))
    monkeypatch.setattr(startup, 'current_user', lambda: 'PC\\owner')
    monkeypatch.setattr(startup, 'get_task', lambda folder: None)
    return startup, service, folder


def test_register_elevated_interactive_task_and_migrate(tmp_path, monkeypatch):
    startup, service, folder = setup_scheduler(monkeypatch)
    legacy = tmp_path / 'ChatCode Remote.lnk'
    legacy.touch()
    python = tmp_path / 'pythonw.exe'
    python.touch()
    definition = service.NewTask.return_value
    folder.RegisterTaskDefinition.return_value = SimpleNamespace(Enabled=True, Definition=definition)
    startup.configure(legacy, python, True)
    assert definition.Principal.RunLevel == 1
    assert definition.Principal.LogonType == 3
    assert definition.Principal.UserId == 'PC\\owner'
    definition.Triggers.Create.assert_called_once_with(9)
    assert definition.Triggers.Create.return_value.UserId == 'PC\\owner'
    assert definition.Actions.Create.return_value.Path == str(python)
    assert definition.Actions.Create.return_value.Arguments == startup.ARGUMENTS
    assert definition.Settings.MultipleInstances == 2
    assert definition.Settings.ExecutionTimeLimit == 'PT0S'
    assert definition.Settings.DisallowStartIfOnBatteries is False
    assert definition.Settings.StopIfGoingOnBatteries is False
    folder.RegisterTaskDefinition.assert_called_once_with(startup.NAME, definition, 6, 'PC\\owner', None, 3)
    assert not legacy.exists()


def test_failed_registration_preserves_legacy_shortcut(tmp_path, monkeypatch):
    startup, service, folder = setup_scheduler(monkeypatch)
    legacy = tmp_path / 'ChatCode Remote.lnk'
    legacy.touch()
    python = tmp_path / 'pythonw.exe'
    python.touch()
    folder.RegisterTaskDefinition.side_effect = PermissionError('Elevation required')
    with pytest.raises(PermissionError):
        startup.configure(legacy, python, True)
    assert legacy.exists()


def test_startup_status_and_disable(tmp_path, monkeypatch):
    startup, service, folder = setup_scheduler(monkeypatch)
    legacy = tmp_path / 'ChatCode Remote.lnk'
    assert not startup.enabled(legacy)
    legacy.touch()
    assert startup.enabled(legacy)
    task = MagicMock()
    task.Enabled = True
    monkeypatch.setattr(startup, 'get_task', lambda folder: task)
    monkeypatch.setattr(startup, 'check_owner', lambda *args: None)
    assert startup.enabled(legacy)
    startup.configure(legacy, tmp_path / 'pythonw.exe', False)
    folder.DeleteTask.assert_called_once_with(startup.NAME, 0)
    assert not legacy.exists()


def test_missing_task_handles_wrapped_com_error():
    from win_gemini_cli import remote_startup as startup
    folder = MagicMock()
    folder.GetTask.side_effect = startup.pywintypes.com_error(-2147352567, 'Exception occurred.', (0, None, None, None, 0, -2147024894), None)
    assert startup.get_task(folder) is None
    folder.GetTask.side_effect = startup.pywintypes.com_error(-2147024891, 'Access denied', None, None)
    with pytest.raises(startup.pywintypes.com_error):
        startup.get_task(folder)


def test_other_user_task_is_not_changed(tmp_path, monkeypatch):
    startup, service, folder = setup_scheduler(monkeypatch)
    task = MagicMock()
    task.Definition.Principal.UserId = 'PC\\other'
    monkeypatch.setattr(startup, 'get_task', lambda folder: task)
    monkeypatch.setattr(startup.win32security, 'LookupAccountName', lambda server, user: (user, '', 0))
    with pytest.raises(PermissionError):
        startup.configure(tmp_path / 'legacy.lnk', tmp_path / 'pythonw.exe', False)
    folder.DeleteTask.assert_not_called()
    folder.RegisterTaskDefinition.assert_not_called()

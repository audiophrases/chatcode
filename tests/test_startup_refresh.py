import sys
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Task Scheduler')


def test_refresh_reuses_matching_task(tmp_path, monkeypatch):
    from win_gemini_cli import remote_startup as startup
    python = tmp_path / 'pythonw.exe'
    python.touch()
    user = 'PC\\owner'
    service, folder = MagicMock(), MagicMock()
    action = NS(Type=0, Path=str(python), Arguments=startup.ARGUMENTS, WorkingDirectory=str(python.parent))
    trigger = NS(Type=9, Enabled=True, UserId=user)
    settings = NS(Enabled=True, AllowDemandStart=True, StartWhenAvailable=True, DisallowStartIfOnBatteries=False, StopIfGoingOnBatteries=False, ExecutionTimeLimit='PT0S', MultipleInstances=2, RestartInterval='PT1M', RestartCount=3)
    definition = NS(Principal=NS(UserId=user, RunLevel=1, LogonType=3), Actions=NS(Count=1, Item=lambda index: action), Triggers=NS(Count=1, Item=lambda index: trigger), Settings=settings)
    task = NS(Enabled=True, Definition=definition)
    monkeypatch.setattr(startup, 'scheduler', lambda: (service, folder))
    monkeypatch.setattr(startup, 'current_user', lambda: user)
    monkeypatch.setattr(startup, 'get_task', lambda folder: task)
    monkeypatch.setattr(startup, 'sid', lambda account: account)
    legacy = tmp_path / 'legacy.lnk'
    assert startup.matches_configuration(task, python, user)
    startup.configure(legacy, python, True)
    folder.RegisterTaskDefinition.assert_not_called()
    service.NewTask.assert_not_called()
    action.Arguments = 'unexpected arguments'
    assert not startup.matches_configuration(task, python, user)
    action.Arguments = startup.ARGUMENTS
    definition.Principal.RunLevel = 0
    assert not startup.matches_configuration(task, python, user)
    definition.Principal.RunLevel = 1
    trigger.UserId = 'PC\\other'
    assert not startup.matches_configuration(task, python, user)

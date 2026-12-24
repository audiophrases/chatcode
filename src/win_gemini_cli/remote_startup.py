"""Manage the opt-in, elevated ChatCode Remote sign-in task on Windows."""
from pathlib import Path

import pywintypes
import win32api
import win32security
from win32com.client import Dispatch

NAME = "ChatCode Remote"
ARGUMENTS = "-I -m win_gemini_cli.remote_tray"


def current_user():
    return win32api.GetUserNameEx(2)  # NameSamCompatible: DOMAIN\\user


def scheduler():
    service = Dispatch("Schedule.Service")
    service.Connect()
    return service, service.GetFolder("\\")


def get_task(folder):
    try:
        return folder.GetTask(NAME)
    except pywintypes.com_error as exc:
        codes = [exc.hresult]
        if exc.excepinfo and isinstance(exc.excepinfo[-1], int):
            codes.append(exc.excepinfo[-1])
        if any((code & 0xFFFFFFFF) in (0x80070002, 0x80070003) for code in codes):
            return None
        raise


def sid(account):
    if account.startswith("S-1-"):
        return win32security.ConvertStringSidToSid(account)
    return win32security.LookupAccountName(None, account)[0]


def check_owner(task, user):
    if task is None:
        return
    if sid(task.Definition.Principal.UserId) != sid(user):
        raise PermissionError("The ChatCode Remote task belongs to another Windows user.")


def enabled(legacy_path: Path):
    _, folder = scheduler()
    task = get_task(folder)
    check_owner(task, current_user())
    return bool(task.Enabled) if task is not None else legacy_path.is_file()


def matches_configuration(task, python: Path, user: str) -> bool:
    """Avoid rewriting an already correct elevated task on routine updates."""
    if task is None or not task.Enabled:
        return False
    definition = task.Definition
    principal = definition.Principal
    if principal.RunLevel != 1 or principal.LogonType != 3:
        return False
    if definition.Actions.Count != 1 or definition.Triggers.Count != 1:
        return False
    action = definition.Actions.Item(1)
    trigger = definition.Triggers.Item(1)
    settings = definition.Settings
    return (
        action.Type == 0
        and Path(action.Path) == python
        and action.Arguments == ARGUMENTS
        and Path(action.WorkingDirectory) == python.parent
        and trigger.Type == 9
        and trigger.Enabled
        and bool(trigger.UserId)
        and sid(trigger.UserId) == sid(user)
        and settings.Enabled
        and settings.AllowDemandStart
        and settings.StartWhenAvailable
        and not settings.DisallowStartIfOnBatteries
        and not settings.StopIfGoingOnBatteries
        and settings.ExecutionTimeLimit == "PT0S"
        and settings.MultipleInstances == 2
        and settings.RestartInterval == "PT1M"
        and settings.RestartCount == 3
    )


def configure(legacy_path: Path, python: Path, enable: bool):
    service, folder = scheduler()
    user = current_user()
    task = get_task(folder)
    check_owner(task, user)
    if not enable:
        if task is not None:
            folder.DeleteTask(NAME, 0)
        legacy_path.unlink(missing_ok=True)
        return
    if not python.is_file():
        raise FileNotFoundError(python)
    if matches_configuration(task, python, user):
        legacy_path.unlink(missing_ok=True)
        return
    definition = service.NewTask(0)
    definition.RegistrationInfo.Description = "Launch ChatCode Remote as administrator at user sign-in."
    principal = definition.Principal
    principal.UserId = user
    principal.LogonType = 3  # InteractiveToken; no stored password
    principal.RunLevel = 1  # HighestAvailable
    trigger = definition.Triggers.Create(9)  # Logon
    trigger.UserId = user
    trigger.Enabled = True
    action = definition.Actions.Create(0)  # Exec
    action.Path = str(python)
    action.Arguments = ARGUMENTS
    action.WorkingDirectory = str(python.parent)
    settings = definition.Settings
    settings.Enabled = True
    settings.AllowDemandStart = True
    settings.StartWhenAvailable = True
    settings.DisallowStartIfOnBatteries = False
    settings.StopIfGoingOnBatteries = False
    settings.ExecutionTimeLimit = "PT0S"
    settings.MultipleInstances = 2  # IgnoreNew
    settings.RestartInterval = "PT1M"
    settings.RestartCount = 3
    registered = folder.RegisterTaskDefinition(NAME, definition, 6, user, None, 3)
    if registered.Definition.Principal.RunLevel != 1 or not registered.Enabled:
        raise RuntimeError("Could not verify elevated ChatCode Remote startup.")
    # Migrate only after registration succeeds.
    legacy_path.unlink(missing_ok=True)


def start():
    _, folder = scheduler()
    task = get_task(folder)
    check_owner(task, current_user())
    if task is None or not task.Enabled:
        raise RuntimeError("ChatCode Remote startup task is not enabled.")
    task.Run("")

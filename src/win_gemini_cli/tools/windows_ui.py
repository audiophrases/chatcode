"""Interact with accessible controls in a specific Windows test window."""

import base64
import json
import subprocess
import sys

from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .common import fail, get_str
from .shell import execute_powershell


_AUTOMATE = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]$request.hwnd)
if (!$root) { throw 'Window is no longer available.' }
$scope = [System.Windows.Automation.TreeScope]::Descendants
if ($request.action -eq 'list') {
    $controls = $root.FindAll($scope, [System.Windows.Automation.Automation]::ControlViewCondition)
    $controls | Select-Object -First 100 | ForEach-Object {
        [PSCustomObject]@{ id = $_.Current.AutomationId; name = $_.Current.Name
            type = $_.Current.ControlType.ProgrammaticName; enabled = $_.Current.IsEnabled }
    } | ConvertTo-Json -Compress
    return
}
$property = [System.Windows.Automation.AutomationElement]::AutomationIdProperty
$match = $request.id
if (!$match) { $property = [System.Windows.Automation.AutomationElement]::NameProperty; $match = $request.name }
$condition = New-Object System.Windows.Automation.PropertyCondition($property, [string]$match)
$patternProperty = [System.Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty
if ($request.action -eq 'set_value') {
    $patternProperty = [System.Windows.Automation.AutomationElement]::IsValuePatternAvailableProperty
}
$supportsAction = New-Object System.Windows.Automation.PropertyCondition($patternProperty, $true)
$controls = $root.FindAll($scope, (New-Object System.Windows.Automation.AndCondition($condition, $supportsAction)))
if ($controls.Count -ne 1) { throw "Expected one matching control, found $($controls.Count)." }
$control = $controls[0]
if ($request.action -eq 'invoke') {
    $control.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
} else {
    $control.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue([string]$request.value)
}
"""


def windows_ui(args: dict, ctx: ExecutionContext) -> ToolExecutionOutput:
    if sys.platform != "win32":
        return fail("Windows UI Automation requires Windows.")
    try:
        action = get_str(args, "action", required=True)
        hwnd = int(args.get("hwnd") or 0)
        if hwnd <= 0 or action not in {"list", "invoke", "set_value"}:
            return fail("Provide a positive window handle and action list, invoke or set_value.")
        request = {"hwnd": hwnd, "action": action}
        if action != "list":
            request.update(id=get_str(args, "id"), name=get_str(args, "name"))
            if bool(request["id"]) == bool(request["name"]):
                return fail("Select a single control by either id or exact name.")
        if action == "set_value":
            request["value"] = get_str(args, "value")
            if request["value"] is None:
                return fail("set_value requires a string value.")
        # Serialize input separately from the fixed PowerShell program, including quotes and newlines in field values.
        encoded = base64.b64encode(json.dumps(request).encode()).decode("ascii")
        load = f"$request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')) | ConvertFrom-Json\n"
        rc, output, error, _ = execute_powershell(load + _AUTOMATE, ctx.cwd, timeout_sec=15, shell="powershell")
        if rc:
            return fail(error.strip() or f"UI Automation exited with {rc}.")
        return ToolExecutionOutput(True, output.strip() or ("No controls found." if action == "list" else f"{action} completed."))
    except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
        return fail(str(exc))


WINDOWS_UI = ToolSpec("win_ui", RiskLevel.DESKTOP, "List, invoke or set an accessible control within one window.",
                      {"hwnd": "handle from win_windows_list", "action": "list|invoke|set_value",
                       "id": "automation ID", "name": "exact accessible name instead of id",
                       "value": "text for set_value"}, windows_ui)

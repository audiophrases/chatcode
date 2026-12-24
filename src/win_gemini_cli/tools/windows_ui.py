"""Inspect and interact with accessible controls within a Windows window."""

import base64
import json
import subprocess
import sys

from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .common import fail, get_bool, get_str
from .shell import execute_powershell


_AUTOMATE = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]$request.hwnd)
if (!$root) { throw 'Window is no longer available.' }
$scope = [System.Windows.Automation.TreeScope]::Descendants
function Describe-Control($element) {
    $current = $element.Current
    $rect = $current.BoundingRectangle
    $bounds = $null
    if (!$rect.IsEmpty) { $bounds = @($rect.X, $rect.Y, $rect.Width, $rect.Height) }
    $patterns = @()
    $state = $null
    $pattern = $null
    if ($element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) { $patterns += 'invoke' }
    if (!$current.IsPassword -and $element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$pattern)) {
        if (!$pattern.Current.IsReadOnly) { $patterns += 'set_value' }
    }
    if ($element.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern)) {
        $patterns += 'set_toggle'
        $state = $pattern.Current.ToggleState.ToString()
    }
    $result = [ordered]@{ id = $current.AutomationId; name = $current.Name; type = $current.ControlType.ProgrammaticName; enabled = $current.IsEnabled; offscreen = $current.IsOffscreen; bounds = $bounds; actions = $patterns }
    if ($null -ne $state) { $result.toggle = $state }
    return [PSCustomObject]$result
}
if ($request.action -eq 'list') {
    $controls = $root.FindAll($scope, [System.Windows.Automation.Automation]::ControlViewCondition)
    $items = @($controls | Select-Object -First 100 | ForEach-Object { Describe-Control $_ })
    ConvertTo-Json -InputObject @{ controls = $items; total = $controls.Count; truncated = ($controls.Count -gt 100) } -Depth 5 -Compress
    return
}
$property = [System.Windows.Automation.AutomationElement]::AutomationIdProperty
$match = $request.id
if (!$match) { $property = [System.Windows.Automation.AutomationElement]::NameProperty; $match = $request.name }
$condition = New-Object System.Windows.Automation.PropertyCondition($property, [string]$match)
$patternProperty = [System.Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty
if ($request.action -eq 'set_value') { $patternProperty = [System.Windows.Automation.AutomationElement]::IsValuePatternAvailableProperty }
if ($request.action -eq 'set_toggle') { $patternProperty = [System.Windows.Automation.AutomationElement]::IsTogglePatternAvailableProperty }
$supportsAction = New-Object System.Windows.Automation.PropertyCondition($patternProperty, $true)
$controls = $root.FindAll($scope, (New-Object System.Windows.Automation.AndCondition($condition, $supportsAction)))
if ($controls.Count -ne 1) { throw "Expected one matching control supporting $($request.action), found $($controls.Count). Use win_input if this control has no supported accessibility pattern." }
$control = $controls[0]
if (!$control.Current.IsEnabled) { throw 'Control is disabled.' }
if ($request.action -eq 'invoke') {
    $control.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
} elseif ($request.action -eq 'set_value') {
    $control.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue([string]$request.value)
} else {
    $toggle = $control.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern)
    $desired = if ($request.checked) { 'On' } else { 'Off' }
    $before = $toggle.Current.ToggleState.ToString()
    if ($before -ne $desired) {
        if ($before -eq 'Indeterminate') { throw 'Control has an indeterminate state; inspect it visually before acting.' }
        $toggle.Toggle()
        for ($i = 0; $i -lt 10 -and $toggle.Current.ToggleState.ToString() -ne $desired; $i++) { Start-Sleep -Milliseconds 100 }
    }
    $after = $toggle.Current.ToggleState.ToString()
    if ($after -ne $desired) { throw "Requested $desired, observed $after. Inspect the application before retrying." }
    @{ name = $control.Current.Name; before = $before; after = $after } | ConvertTo-Json -Compress
}
"""


def windows_ui(args: dict, ctx: ExecutionContext) -> ToolExecutionOutput:
    if sys.platform != "win32":
        return fail("Windows UI Automation requires Windows.")
    try:
        action = get_str(args, "action", required=True)
        hwnd = int(args.get("hwnd") or 0)
        if hwnd <= 0 or action not in {"list", "invoke", "set_value", "set_toggle"}:
            return fail("Provide a positive window handle and action list, invoke, set_value or set_toggle.")
        request = {"hwnd": hwnd, "action": action}
        if action != "list":
            request.update(id=get_str(args, "id"), name=get_str(args, "name"))
            if bool(request["id"]) == bool(request["name"]):
                return fail("Select a single control by either id or exact name.")
        if action == "set_value":
            request["value"] = get_str(args, "value")
            if request["value"] is None:
                return fail("set_value requires a string value.")
        if action == "set_toggle":
            if "checked" not in args:
                return fail("set_toggle requires checked=true or checked=false.")
            request["checked"] = get_bool(args, "checked")
        encoded = base64.b64encode(json.dumps(request).encode()).decode("ascii")
        load = f"$request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')) | ConvertFrom-Json\n"
        rc, output, error, _ = execute_powershell(load + _AUTOMATE, ctx.cwd, timeout_sec=15, shell="powershell")
        if rc:
            return fail(error.strip() or f"UI Automation exited with {rc}.")
        return ToolExecutionOutput(True, output.strip() or ("No controls found." if action == "list" else f"{action} completed."))
    except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
        return fail(str(exc))


WINDOWS_UI = ToolSpec("win_ui", RiskLevel.DESKTOP, "Inspect, invoke, fill or set an accessible checkbox within one window.",
                      {"hwnd": "handle from win_windows_list", "action": "list|invoke|set_value|set_toggle",
                       "id": "automation ID", "name": "exact accessible name instead of id",
                       "value": "text for set_value", "checked": "bool for set_toggle"}, windows_ui)

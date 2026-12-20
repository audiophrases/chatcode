"""Tests for safety assessment, risk policies, and dangerous command detection."""

from pathlib import Path

from win_gemini_cli.models import ApprovalMode, ExecutionContext, ToolCall
from win_gemini_cli.safety import assess_tool_call, is_read_only_command
from win_gemini_cli.tools import get_tool_map


def _ctx(tmp_path: Path) -> ExecutionContext:
    return ExecutionContext(
        cwd=tmp_path,
        captures_dir=tmp_path / ".relay_captures",
        session_dir=tmp_path / ".relay_logs",
    )


def test_guarded_auto_mode_asks_only_for_calls_with_a_warning(tmp_path: Path):
    ctx = _ctx(tmp_path)
    tools = get_tool_map()

    def asks(tool: str, **args) -> bool:
        return assess_tool_call(ToolCall(id="1", tool=tool, args=args), tools[tool], ApprovalMode.AUTO_GUARDED, set(), ctx).requires_prompt

    assert not asks("fs_write", path="notes.txt", content="x")
    assert not asks("win_powershell", command="Get-ChildItem")
    assert asks("win_powershell", command="Remove-Item build -Recurse")
    assert asks("fs_manage", action="delete", source="notes.txt", permanent=True)
    assert asks("win_kill_process", pid=1234, force=True)


def test_full_auto_never_prompts_but_preserves_risk_classification(tmp_path: Path):
    ctx, tools = _ctx(tmp_path), get_tool_map()
    cases = [
        ("fs_write", {"path": "notes.txt", "content": "x"}, False),
        ("win_powershell", {"command": "Remove-Item build -Recurse -Force"}, True),
        ("fs_manage", {"action": "delete", "source": "notes.txt", "permanent": True}, True),
        ("win_kill_process", {"pid": 1234, "force": True}, False),
    ]
    for tool, args, high_danger in cases:
        call = ToolCall(id="1", tool=tool, args=args)
        assessment = assess_tool_call(call, tools[tool], ApprovalMode.AUTO, set(), ctx)
        assert not assessment.requires_prompt
        assert assessment.high_danger == high_danger
        if high_danger:
            assert assessment.reasons
            assert not assessment.allow_session_trust


def test_tiered_auto_approves_read_and_prompts_write(tmp_path: Path):
    tools = get_tool_map()
    ctx = _ctx(tmp_path)

    read_call = ToolCall(id="1", tool="fs_list", args={"path": str(tmp_path)})
    read_assess = assess_tool_call(read_call, tools["fs_list"], ApprovalMode.TIERED, set(), ctx)
    assert not read_assess.requires_prompt
    assert not read_assess.high_danger

    write_call = ToolCall(id="2", tool="fs_write", args={"path": str(tmp_path / "a.txt"), "content": "hi"})
    write_assess = assess_tool_call(write_call, tools["fs_write"], ApprovalMode.TIERED, set(), ctx)
    assert write_assess.requires_prompt
    assert write_assess.allow_session_trust
    assert write_assess.preview == "hi"


def test_ask_all_prompts_even_on_read(tmp_path: Path):
    tools = get_tool_map()
    ctx = _ctx(tmp_path)
    read_call = ToolCall(id="1", tool="fs_list", args={"path": str(tmp_path)})
    assess = assess_tool_call(read_call, tools["fs_list"], ApprovalMode.ASK_ALL, set(), ctx)
    assert assess.requires_prompt


def test_dangerous_shell_and_permanent_delete_flagged(tmp_path: Path):
    tools = get_tool_map()
    ctx = _ctx(tmp_path)

    ps_call = ToolCall(
        id="1",
        tool="win_powershell",
        args={"command": "Remove-Item C:/temp -Recurse -Force"},
    )
    ps_assess = assess_tool_call(ps_call, tools["win_powershell"], ApprovalMode.AUTO_SAFE, {"win_powershell"}, ctx)
    assert ps_assess.requires_prompt
    assert ps_assess.high_danger
    assert not ps_assess.allow_session_trust
    assert ps_assess.reasons

    del_call = ToolCall(
        id="2",
        tool="fs_manage",
        args={"action": "delete", "source": str(tmp_path / "x.txt"), "permanent": True},
    )
    del_assess = assess_tool_call(del_call, tools["fs_manage"], ApprovalMode.TIERED, {"fs_manage"}, ctx)
    assert del_assess.requires_prompt
    assert del_assess.high_danger
    assert not del_assess.allow_session_trust


READ_ONLY = [
    "Get-ChildItem", "dir -Force", "ls src", "git status", "git -C D:/x --no-pager log --oneline -n 5",
    "Get-Content README.md | Select-Object -First 20", "cd src; Select-String -Path *.py -Pattern 'a|b;c'",
    "git branch -a", "git branch", "git stash list", "git config --get user.name", "git remote -v", "git tag",
    "ipconfig", "ipconfig /all", "node --version", "pip list", "pip show requests", "npm ls --depth=0",
    "Get-Process | Sort-Object CPU -Descending | Select-Object -First 5", "git log --pretty=format:'%h %s' -n 3",
    "Get-ChildItem $env:TEMP -Recurse -Filter *.log", "where.exe python", "git diff HEAD~1 -- src/app.js",
    "Get-Content package.json -Raw | ConvertFrom-Json | Select-Object -ExpandProperty scripts", "git show HEAD:README.md",
    "Get-Service | Where-Object Status -eq Running | Format-Table -AutoSize", "Test-Path D:/x; whoami; hostname",
    "netstat -ano | findstr :3000", "Get-NetTCPConnection -LocalPort 8000", "reg query HKCU/Software/x",
]
CHANGES_OR_UNSURE = [
    "Remove-Item x", "Get-ChildItem > out.txt", "Get-Process | Stop-Process", "git push", "git commit -m x",
    "git branch new", "git branch -D old", "git stash", "git stash push", "git config user.name x",
    "git config --global user.name x", "git tag v1", "git remote add x y", "git checkout main",
    "Get-ChildItem | ForEach-Object { Remove-Item $_ }", "& ./run.ps1", ". ./profile.ps1", "$x = 1",
    "Get-Content (Remove-Item x)", "Write-Output \"$(Remove-Item x)\"", "ipconfig /release", "ipconfig /flushdns",
    "git -c core.pager=calc log", "git diff --output=x", "git diff --ext-diff", "git grep -O foo",
    "python script.py", "python -c 1", "node app.js", "npm install", "npm run build", "pip install x",
    "Get-Help Get-Process -Online", "iex 'dir'", "Invoke-Expression 'dir'", "Get-Process | % Kill",
    "Get-ChildItem `\n; Remove-Item x", "Set-Content a b", "Write-Output x | Out-File y", "Get-Item x | Tee-Object y",
    "Get-ChildItem \"unclosed", "Start-Process notepad", "reg add HKCU/x", "cmd /c del x", "Get-ChildItem @args",
    "C:/tools/whoami.exe", "if ($true) { dir }", "Get-Content x < y", "Copy-Item a b", "mkdir x", "Get-Clipboard",
]


def test_read_only_powershell_commands_run_without_asking_where_read_only_tools_do(tmp_path: Path):
    ctx, tools = _ctx(tmp_path), get_tool_map()

    def asks(command: str, mode: ApprovalMode = ApprovalMode.TIERED) -> bool:
        call = ToolCall(id="1", tool="win_powershell", args={"command": command})
        return assess_tool_call(call, tools["win_powershell"], mode, set(), ctx).requires_prompt

    assert [command for command in READ_ONLY if not is_read_only_command(command)] == []
    assert [command for command in CHANGES_OR_UNSURE if is_read_only_command(command)] == []
    assert not asks("git status") and not asks("git status", ApprovalMode.AUTO_SAFE)
    assert asks("git status", ApprovalMode.ASK_ALL)
    assert asks("npm install") and asks("Remove-Item x", ApprovalMode.AUTO_SAFE)
    # win_cmd is cmd.exe, whose syntax this does not read: it always asks.
    call = ToolCall(id="2", tool="win_cmd", args={"command": "dir"})
    assert assess_tool_call(call, tools["win_cmd"], ApprovalMode.TIERED, set(), ctx).requires_prompt


def test_pushes_typed_as_commands_are_warned_about_like_git_push(tmp_path: Path):
    ctx, tools = _ctx(tmp_path), get_tool_map()

    def assess(command: str, mode: ApprovalMode = ApprovalMode.TIERED):
        call = ToolCall(id="1", tool="win_powershell", args={"command": command})
        return assess_tool_call(call, tools["win_powershell"], mode, set(), ctx)

    forced = assess("git push --force origin feature", ApprovalMode.AUTO_GUARDED)
    assert forced.high_danger and forced.requires_prompt
    forced_auto = assess("git push --force origin feature", ApprovalMode.AUTO)
    assert forced_auto.high_danger and not forced_auto.requires_prompt
    to_main_tiered = assess("git push origin main", ApprovalMode.TIERED)
    assert not to_main_tiered.high_danger and to_main_tiered.requires_prompt
    assert to_main_tiered.reasons == ["Pushes directly to protected/primary branch 'main'"]
    to_main_auto = assess("git push origin main", ApprovalMode.AUTO)
    assert not to_main_auto.high_danger and not to_main_auto.requires_prompt
    assert not to_main_auto.reasons
    assert not assess("git push origin feature", ApprovalMode.AUTO).requires_prompt

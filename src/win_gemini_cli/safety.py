"""Safety assessment, dangerous command/path detection, and interactive approval policy."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from .models import ApprovalMode, ExecutionContext, RiskLevel, ToolCall, ToolSpec
from .tools.common import get_bool, resolve_windows_path
from .tools.filesystem import build_write_edit_preview
from .tools.git_tools import build_git_preview, get_current_branch

_DANGEROUS_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(format-volume|diskpart|bcdedit|cipher\s+/w)\b", re.IGNORECASE), "Disk/boot destructive system utility"),
    (re.compile(r"\b(stop-computer|restart-computer|shutdown(\.exe)?\s+/[sr])\b", re.IGNORECASE), "System shutdown/restart command"),
    (re.compile(r"\b(remove-item|rm|del|erase|rd|rmdir)\b.*(-recurse|-force|/s\b|/q\b)", re.IGNORECASE), "Recursive or forced deletion command"),
    (re.compile(r"\breg(\.exe)?\s+(delete|add)\b", re.IGNORECASE), "Windows Registry modification"),
    (re.compile(r"\b(set-executionpolicy|net\s+user|net\s+localgroup|takeown|icacls)\b", re.IGNORECASE), "Security/permissions/account modification"),
    (re.compile(r"\b(invoke-expression|iex)\b", re.IGNORECASE), "Dynamic PowerShell code evaluation (IEX)"),
    (re.compile(r"(c:\\windows|c:/windows|system32)", re.IGNORECASE), "Targets Windows system directory"),
    (re.compile(r"\bgit\b.*\bpush\b.*(--force|\s-f\b|\s\+\S)", re.IGNORECASE), "Force push (rewrites the remote branch's history)"),
]

# PowerShell commands that only look. They run without asking where read-only tools do (assess_tool_call).
# Names are lowercase, aliases included. Nothing here writes, deletes, starts or stops anything, or runs code it is
# given; the commands that do (Set-Content, Remove-Item, Start-Process, ForEach-Object, Invoke-*...) are left out.
_READ_ONLY_COMMANDS = frozenset("""
    get-childitem gci dir ls get-content gc cat type select-string sls get-item gi get-itemproperty gp
    get-itempropertyvalue gpv test-path resolve-path rvpa get-location gl pwd split-path join-path
    set-location sl cd chdir push-location pushd pop-location popd
    get-process gps ps get-service gsv get-date get-command gcm get-help help get-alias gal get-member gm
    where-object where select-object select sort-object sort measure-object measure group-object group
    format-table ft format-list fl format-wide fw out-string out-host out-null get-unique compare-object
    convertto-json convertfrom-json convertto-csv convertfrom-csv convertto-html convertfrom-stringdata select-xml format-hex
    get-filehash get-acl get-psdrive gdr get-psprovider get-volume get-disk get-partition get-ciminstance gcim
    get-computerinfo get-hotfix get-uptime get-timezone get-culture get-host get-history h get-module
    get-executionpolicy get-localuser get-localgroup get-localgroupmember get-scheduledtask get-appxpackage
    get-nettcpconnection get-netudpendpoint get-netipaddress get-netadapter get-netipconfiguration get-netroute
    test-netconnection resolve-dnsname get-printer get-winevent
    write-output echo write-host
    hostname whoami systeminfo tasklist netstat findstr tree nslookup ping
""".split())
# Some programs only look with the right arguments: `git status` does, `git push` does not.
_GIT_READ_ONLY = frozenset({"status", "diff", "log", "show", "blame", "grep", "ls-files", "ls-tree", "rev-parse",
                            "describe", "shortlog", "cat-file", "whatchanged", "rev-list", "name-rev", "count-objects"})
# Subcommands that list with these flags, and change something with others (`git branch new` creates one).
_GIT_LISTING = {
    "branch": {"-a", "-r", "-v", "-vv", "--all", "--remotes", "--list", "--show-current", "--verbose", "--no-color"},
    "tag": {"-l", "--list", "-n"},
    "remote": {"-v", "--verbose"},
    "stash": {"list", "show"},  # and only with one of these: a bare `git stash` puts the changes away
    "config": {"--get", "--get-all", "--list", "-l", "--get-regexp", "--show-origin", "--global", "--local"},
}
_VERSION_FLAGS = {"--version", "-v", "-V", "version", "--info"}
_VERSION_PROGRAMS = frozenset({"node", "npm", "npx", "pnpm", "yarn", "bun", "deno", "python", "python3", "py", "pip",
                               "pip3", "uv", "dotnet", "java", "go", "cargo", "rustc", "gh", "code", "docker"})
_LISTING_PROGRAMS = {"pip": {"list", "show", "freeze"}, "pip3": {"list", "show", "freeze"}, "npm": {"ls", "list"},
                     "ipconfig": {"/all", "/displaydns"}, "reg": {"query"}}
# Anything that can run code, write a file or hide what runs: script blocks, subexpressions, the call operator,
# redirection, splatting and the escape character.
_UNSAFE_CHARS = set("(){}&<>@`")


def _split_statements(command: str) -> list[str] | None:
    """The command's statements and pipeline stages, split outside quotes, or None if a quote is left open."""
    parts, current, quote = [], [], ""
    for ch in command:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch in "|;\n\r":
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    if quote:
        return None
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def _words(statement: str) -> list[str]:
    try:
        return [word.strip("'\"") for word in shlex.split(statement, posix=False)]
    except ValueError:
        return []


def _git_reads(args: list[str]) -> bool:
    # Global options first: -C <dir> and --no-pager only. -c can set a pager or an alias that runs a program.
    while args and args[0].startswith("-"):
        if args[0] == "--no-pager":
            args = args[1:]
        elif args[0] == "-C" and len(args) > 1:
            args = args[2:]
        else:
            return False
    if not args:
        return False
    sub, rest = args[0].lower(), args[1:]
    # Options that write a file or start a program: --output, --ext-diff, git grep's -O (open in a pager).
    if any(arg.startswith(("--output", "--ext-diff", "-O", "--open-files-in-pager", "--exec")) for arg in rest):
        return False
    if sub in _GIT_READ_ONLY:
        return True
    allowed = _GIT_LISTING.get(sub)
    if allowed is None:
        return False
    if sub == "stash":
        return bool(rest) and rest[0] in allowed
    if sub == "config":
        # `git config --get name` reads; `git config name value` sets.
        flags = [arg for arg in rest if arg.startswith("-")]
        return bool(flags) and all(flag in allowed for flag in flags) and len(rest) - len(flags) <= 1
    return all(arg in allowed for arg in rest)


def is_read_only_command(command: str) -> bool:
    """Whether a PowerShell command only looks at things: every stage of it a known read-only command.

    Strict on purpose. Anything it cannot be sure of, it leaves to the user's approval.
    """
    if not command or len(command) > 2000 or _UNSAFE_CHARS & set(command):
        return False
    statements = _split_statements(command)
    if not statements:
        return False
    for statement in statements:
        words = _words(statement)
        if not words:
            return False
        name = words[0].lower()
        name = name[:-4] if name.endswith(".exe") else name
        args = words[1:]
        if name == "git":
            if not _git_reads(args):
                return False
        elif name == "ipconfig":
            if not all(arg.lower() in _LISTING_PROGRAMS[name] for arg in args):
                return False  # ipconfig /release, /renew, /flushdns change the network
        elif name in _LISTING_PROGRAMS:
            if not args or args[0].lower() not in _LISTING_PROGRAMS[name]:
                return False
        elif name in _VERSION_PROGRAMS:
            if len(args) != 1 or args[0] not in _VERSION_FLAGS:
                return False
        elif name not in _READ_ONLY_COMMANDS or any(arg.lower() == "-online" for arg in args):
            return False  # Get-Help -Online opens a browser
    return True


@dataclass(slots=True)
class SafetyAssessment:
    """Risk evaluation for a single tool call."""

    requires_prompt: bool
    high_danger: bool
    allow_session_trust: bool
    reasons: list[str]
    preview: str | None = None


def trust_key(call: ToolCall) -> str:
    if call.tool in {"win_screenshot", "win_input"}:
        try:
            if get_bool(call.args, "attach"):
                return f"{call.tool}:attach"
        except ValueError:
            pass  # the screenshot handler rejects malformed arguments before capturing
    if call.tool == "win_ui" and call.args.get("action") == "list":
        return "win_ui:list"
    return call.tool


def assess_tool_call(
    call: ToolCall,
    spec: ToolSpec | None,
    mode: ApprovalMode,
    session_trusted_tools: set[str],
    ctx: ExecutionContext,
) -> SafetyAssessment:
    """Determine risk level, danger warnings, preview, and whether user approval is needed."""
    if spec is None:
        return SafetyAssessment(
            requires_prompt=False,
            high_danger=False,
            allow_session_trust=False,
            reasons=[f"Unknown tool '{call.tool}'"],
        )

    reasons: list[str] = []
    high_danger = False

    if spec.risk == RiskLevel.EXEC:
        cmd_text = str(call.args.get("command", ""))
        for pat, desc in _DANGEROUS_COMMAND_PATTERNS:
            if pat.search(cmd_text):
                high_danger = True
                reasons.append(desc)
        if call.tool in {"win_powershell", "win_cmd", "test_app_start"} and re.search(r"\bgit\b.*\bpush\b", cmd_text, re.IGNORECASE):
            named = re.search(r"\b(main|master)\b", cmd_text, re.IGNORECASE)
            branch = (named.group(1) if named else get_current_branch(ctx.cwd) or "").lower()
            if branch in {"main", "master"} and mode not in {ApprovalMode.AUTO_GUARDED, ApprovalMode.AUTO}:
                reasons.append(f"Pushes directly to protected/primary branch '{branch}'")
        if call.tool == "win_kill_process" and call.args.get("force"):
            reasons.append("Force-terminates process without graceful shutdown")
        if call.tool == "git_push":
            if call.args.get("force_with_lease") is True:
                high_danger = True
                reasons.append("Uses --force-with-lease (rewrites remote branch history)")
            try:
                repo_dir = resolve_windows_path(
                    call.args.get("repo_path") if isinstance(call.args.get("repo_path"), str) else None,
                    ctx.cwd,
                    default=ctx.cwd,
                )
            except ValueError:
                repo_dir = ctx.cwd
            branch_name = str(call.args.get("branch") or get_current_branch(repo_dir) or "").lower()
            if branch_name in {"main", "master"} and mode not in {ApprovalMode.AUTO_GUARDED, ApprovalMode.AUTO}:
                reasons.append(f"Pushes directly to protected/primary branch '{branch_name}'")

    if call.tool == "fs_manage":
        action = str(call.args.get("action", "")).lower()
        src = str(call.args.get("source", ""))
        if action == "delete" and call.args.get("permanent") is True:
            high_danger = True
            reasons.append("Permanent deletion (bypasses Recycle Bin)")
        if re.search(r"(^[a-z]:[/\\]?$|windows[/\\]system32)", src, re.IGNORECASE):
            high_danger = True
            reasons.append("Targets drive root or Windows system path")

    if call.tool in {"fs_write", "fs_edit"}:
        target = str(call.args.get("path", ""))
        if re.search(r"(windows[/\\]system32|program files)", target, re.IGNORECASE):
            high_danger = True
            reasons.append("Writes inside protected Windows/Program Files location")

    preview = build_write_edit_preview(call.tool, call.args, ctx) or build_git_preview(call.tool, call.args, ctx)

    # A read-only tool, or a PowerShell command made only of read-only commands (`git status`, `Get-Content`...).
    looks_only = spec.risk == RiskLevel.READ or trust_key(call) == "win_ui:list" or (
        call.tool == "win_powershell" and not reasons and is_read_only_command(str(call.args.get("command", ""))))

    # Determine whether we prompt the user
    if mode == ApprovalMode.AUTO:
        requires_prompt = False
    elif high_danger:
        requires_prompt = True
    elif mode == ApprovalMode.ASK_ALL:
        requires_prompt = True
    elif mode == ApprovalMode.AUTO_GUARDED:
        requires_prompt = bool(reasons)
    elif mode == ApprovalMode.TIERED:
        if looks_only:
            requires_prompt = False
        elif trust_key(call) in session_trusted_tools:
            requires_prompt = False
        else:
            requires_prompt = True
    else:  # AUTO_SAFE
        if looks_only or trust_key(call) == "win_screenshot":
            requires_prompt = False
        elif trust_key(call) in session_trusted_tools:
            requires_prompt = False
        else:
            requires_prompt = True

    allow_session_trust = (not high_danger) and (spec.risk != RiskLevel.EXEC)
    return SafetyAssessment(
        requires_prompt=requires_prompt,
        high_danger=high_danger,
        allow_session_trust=allow_session_trust,
        reasons=reasons,
        preview=preview,
    )

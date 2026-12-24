"""Shared data structures for the chatcode relay."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

if TYPE_CHECKING:
    from .bridge import BrowserBridge
    from .tools.test_app import ManagedApp


class RiskLevel(str, Enum):
    """Risk classification for Windows OS tools."""

    READ = "read"
    WRITE = "write"
    EXEC = "exec"
    DESKTOP = "desktop"


class ApprovalMode(str, Enum):
    """User confirmation policy before running tools requested by Gemini Neon."""

    ASK_ALL = "ask-all"
    TIERED = "tiered"  # Auto-approve READ tools; confirm WRITE, EXEC, DESKTOP
    AUTO_SAFE = "auto-safe"  # Auto-approve READ and DESKTOP inspection; confirm WRITE & EXEC
    AUTO_GUARDED = "auto-guarded"  # Run automatically except calls with a safety warning
    AUTO = "auto"  # Run every call without an approval prompt


@dataclass(slots=True)
class ExecutionContext:
    """Runtime execution state passed to every tool."""

    cwd: Path
    captures_dir: Path
    session_dir: Path
    default_shell: str = "pwsh"
    bridge: BrowserBridge | None = None  # Chrome extension link; None when --no-bridge
    # Names this terminal in the chat's tool-call JSON, so other terminals on the same computer skip it.
    session_tag: str | None = None
    # This terminal's color (sessions.COLORS), on its web UI and its chat's tab in Chrome.
    session_color: str | None = None
    test_loop: bool = False
    test_apps: dict[str, ManagedApp] = field(default_factory=dict)
    desktop_frame: dict[str, Any] | None = None


@dataclass(slots=True)
class ToolExecutionOutput:
    """Result returned by an individual tool handler."""

    ok: bool
    output: str
    data: dict[str, Any] | None = None
    error: str | None = None
    artifacts: list[str] = field(default_factory=list)
    previews: list[str] = field(default_factory=list)  # artifacts explicitly selected for this chat message
    status: Literal["warning", "timeout"] | None = None
    exit_code: int | None = None


@dataclass(slots=True)
class ToolSpec:
    """Metadata and handler for one registered agentic tool."""

    name: str
    risk: RiskLevel
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any], ExecutionContext], ToolExecutionOutput]


@dataclass(slots=True)
class ToolCall:
    """Single parsed tool invocation requested by Gemini Neon."""

    id: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParsedRelayMessage:
    """Parsed clipboard payload from Gemini Neon."""

    kind: Literal["tool_calls", "final_answer", "parse_error", "ignored"]
    thought: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    final_answer: str | None = None
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    raw_json: str | None = None
    session: str | None = None  # the "session" tag in the JSON: which terminal the reply is for


@dataclass(slots=True)
class ToolCallOutcome:
    """Recorded execution outcome for one tool call in a relay turn."""

    call: ToolCall
    status: Literal["ok", "warning", "error", "timeout", "denied"]
    duration_ms: int
    output: str
    artifacts: list[str] = field(default_factory=list)
    previews: list[str] = field(default_factory=list)
    exit_code: int | None = None

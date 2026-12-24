"""Tool execution engine and JSONL audit logger."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .models import (
    ApprovalMode,
    ExecutionContext,
    ToolCall,
    ToolCallOutcome,
    ToolSpec,
)
from .protocol import prune_overflow_files
from .safety import SafetyAssessment, assess_tool_call, trust_key
from .tools import get_tool_map

ConfirmCallback = Callable[[ToolCall, ToolSpec, SafetyAssessment, int, int], str]
# Called with the call's 1-based index: StartCallback right before a call runs (with whether the approval
# policy required asking for it), FinishCallback with every outcome, including denied and unknown calls.
StartCallback = Callable[[int, ToolCall, bool], None]
FinishCallback = Callable[[int, ToolCallOutcome], None]


class RelayRunner:
    """Executes parsed tool calls with tiered approval, logging, and artifact tracking."""

    def __init__(
        self,
        ctx: ExecutionContext,
        mode: ApprovalMode = ApprovalMode.TIERED,
    ) -> None:
        self.ctx = ctx
        self.mode = mode
        self.tool_map: dict[str, ToolSpec] = get_tool_map()
        self.session_trusted_tools: set[str] = set()
        self.last_artifacts: list[str] = []
        self.total_turns: int = 0
        self.total_calls: int = 0
        self.total_denied: int = 0
        self.total_errors: int = 0

        log_dir = ctx.session_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        prune_overflow_files(log_dir)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_path: Path = log_dir / f"relay_{stamp}.jsonl"

    def _write_log(self, entry: dict) -> None:
        try:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def log_event(self, event: str, **data: Any) -> None:
        """Add something the relay saw, other than a tool call, to this session's log."""
        self._write_log({"ts": datetime.now().isoformat(), "event": event, **data})

    def execute_batch(
        self,
        calls: list[ToolCall],
        confirm_fn: ConfirmCallback,
        thought: str | None = None,
        on_start: StartCallback | None = None,
        on_finish: FinishCallback | None = None,
    ) -> list[ToolCallOutcome]:
        """Run a batch of tool calls from one Neon turn, returning outcomes in order."""
        self.total_turns += 1
        outcomes: list[ToolCallOutcome] = []
        approve_remaining_safe = False
        batch_artifacts: list[str] = []

        def finish(outcome: ToolCallOutcome) -> None:
            outcomes.append(outcome)
            if on_finish is not None:
                on_finish(len(outcomes), outcome)

        for idx, call in enumerate(calls, start=1):
            self.total_calls += 1
            spec = self.tool_map.get(call.tool)
            if spec is None:
                self.total_errors += 1
                available = ", ".join(sorted(self.tool_map))
                outcome = ToolCallOutcome(
                    call=call,
                    status="error",
                    duration_ms=0,
                    output=f"Unknown tool '{call.tool}'. Available tools: {available}",
                )
                finish(outcome)
                self._write_log(
                    {
                        "ts": datetime.now().isoformat(),
                        "turn": self.total_turns,
                        "id": call.id,
                        "tool": call.tool,
                        "status": "error",
                        "error": "unknown_tool",
                    }
                )
                continue

            assessment = assess_tool_call(call, spec, self.mode, self.session_trusted_tools, self.ctx)
            approved = True

            if assessment.requires_prompt:
                if approve_remaining_safe and not assessment.high_danger:
                    approved = True
                else:
                    decision = confirm_fn(call, spec, assessment, idx, len(calls))
                    if decision == "always" and assessment.allow_session_trust:
                        self.session_trusted_tools.add(trust_key(call))
                    elif decision == "batch" and not assessment.high_danger:
                        approve_remaining_safe = True
                    elif decision != "yes":
                        approved = False

            if not approved:
                self.total_denied += 1
                outcome = ToolCallOutcome(
                    call=call,
                    status="denied",
                    duration_ms=0,
                    output="User denied execution of this tool call.",
                )
                finish(outcome)
                self._write_log(
                    {
                        "ts": datetime.now().isoformat(),
                        "turn": self.total_turns,
                        "id": call.id,
                        "tool": call.tool,
                        "args": call.args,
                        "status": "denied",
                    }
                )
                continue

            if on_start is not None:
                on_start(idx, call, assessment.requires_prompt)
            t0 = time.perf_counter()
            try:
                res = spec.handler(call.args, self.ctx)
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                status = "ok" if res.ok else (res.status or "error")
                if not res.ok:
                    self.total_errors += 1
                outcome = ToolCallOutcome(
                    call=call,
                    status=status,
                    duration_ms=elapsed_ms,
                    output=res.output,
                    artifacts=res.artifacts,
                    previews=res.previews,
                    exit_code=res.exit_code,
                )
                batch_artifacts.extend(res.artifacts)
            except Exception as exc:
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                self.total_errors += 1
                outcome = ToolCallOutcome(
                    call=call,
                    status="error",
                    duration_ms=elapsed_ms,
                    output=f"Unhandled tool error ({type(exc).__name__}): {exc}",
                )

            finish(outcome)
            self._write_log(
                {
                    "ts": datetime.now().isoformat(),
                    "turn": self.total_turns,
                    "thought": thought,
                    "id": call.id,
                    "tool": call.tool,
                    "args": call.args,
                    "status": outcome.status,
                    "duration_ms": outcome.duration_ms,
                    "artifacts": outcome.artifacts,
                    **({"exit_code": outcome.exit_code} if outcome.exit_code is not None else {}),
                    **({"error": outcome.output[:2000]} if outcome.status != "ok" else {}),
                }
            )

        if batch_artifacts:
            self.last_artifacts = batch_artifacts
        return outcomes

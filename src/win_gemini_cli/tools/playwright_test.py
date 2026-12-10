"""Replay a browser scenario with an isolated Chrome session for each named user."""

from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from playwright.sync_api import Error as PlaywrightError, Page, expect, sync_playwright

from ..autopilot import MAX_IMAGE_BATCH_BYTES
from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .common import fail, get_int, get_str


_FIELDS = {
    "goto": ("path",), "click": ("selector",), "fill": ("selector", "value"), "press": ("selector", "key"),
    "expect_visible": ("selector",), "expect_text": ("selector", "text"), "expect_value": ("selector", "value"),
    "expect_css": ("selector", "property", "value"), "screenshot": (),
}


def _validate(steps: object) -> None:
    if not isinstance(steps, list) or not 1 <= len(steps) <= 50:
        raise ValueError("Provide 1 to 50 steps.")
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not isinstance(action := step.get("action"), str) or action not in _FIELDS:
            raise ValueError(f"Unknown action at step {index}. Choose from {', '.join(_FIELDS)}.")
        get_str(step, "user", "default", required=True)
        for field in _FIELDS[action]:
            if not isinstance(step.get(field), str) or (field not in ("value", "text") and not step[field].strip()):
                raise ValueError(f"Step {index} ({action}) needs a string '{field}'.")


def _interact(page: Page, step: dict, url: str, timeout: int) -> None:
    action = step["action"]
    if action == "goto":
        page.goto(urljoin(url, step["path"]), wait_until="domcontentloaded", timeout=timeout)
        return
    target = page.locator(step["selector"])
    if action == "click":
        target.click(timeout=timeout)
    elif action == "fill":
        target.fill(step["value"], timeout=timeout)
    elif action == "press":
        target.press(step["key"], timeout=timeout)
    elif action == "expect_visible":
        expect(target).to_be_visible(timeout=timeout)
    elif action == "expect_text":
        expect(target).to_have_text(step["text"], timeout=timeout)
    elif action == "expect_value":
        expect(target).to_have_value(step["value"], timeout=timeout)
    elif action == "expect_css":
        expect(target).to_have_css(step["property"], step["value"], timeout=timeout)


def run_scenario(args: dict, ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        url = get_str(args, "url", required=True)
        if urlsplit(url).scheme not in {"http", "https"} or not urlsplit(url).hostname:
            raise ValueError("Provide the application's http(s) URL.")
        steps = args.get("steps")
        _validate(steps)
        seconds = get_int(args, "timeout_sec", 60, minimum=1, maximum=300)
    except ValueError as exc:
        return fail(str(exc))

    deadline = time.monotonic() + seconds
    result = ToolExecutionOutput(True, "")
    lines: list[str] = []
    prefix = uuid4().hex[:12]

    def timeout() -> int:
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError(f"Scenario exceeded {seconds}s.")
        return min(remaining, 10_000)

    def capture(page: Page, label: str, timeout_ms: int) -> None:
        path = ctx.captures_dir / f"browser-{prefix}-{len(result.artifacts) + 1}.jpg"
        page.screenshot(path=str(path), type="jpeg", quality=88, timeout=timeout_ms)
        result.artifacts.append(str(path))
        lines.append(f"{label}: {path.name}")

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True, timeout=timeout())
            pages: dict[str, Page] = {}
            page = None
            try:
                ctx.captures_dir.mkdir(parents=True, exist_ok=True)
                for index, step in enumerate(steps, 1):
                    user, action = step.get("user", "default"), step["action"]
                    label = f"Step {index} ({user}, {action})"
                    page = pages.get(user)
                    if page is None:
                        # Browser.new_page creates a new context, with separate cookies and storage.
                        page = pages[user] = browser.new_page(viewport={"width": 1280, "height": 720})
                        if action != "goto":
                            page.goto(url, wait_until="domcontentloaded", timeout=timeout())
                    if action == "screenshot":
                        capture(page, label, timeout())
                    else:
                        _interact(page, step, url, timeout())
                        lines.append(f"{label} OK")
                if action != "screenshot":
                    capture(page, f"Final screen ({user})", timeout())
            except (PlaywrightError, AssertionError, TimeoutError) as exc:
                result.ok = False
                result.error = f"{label} failed: {exc}"
                lines.append(result.error)
                if page and not page.is_closed():
                    try:
                        capture(page, f"Failure screen ({user})", 3000)
                    except PlaywrightError as capture_error:
                        lines.append(f"Could not capture failure screen: {capture_error}")
            finally:
                browser.close()
    except (OSError, PlaywrightError, TimeoutError) as exc:
        result.ok = False
        result.error = str(exc)
        lines.append(f"Browser test error: {exc}")

    # Keep every capture on disk. Send the latest evidence first within the bridge's message budget.
    remaining = MAX_IMAGE_BATCH_BYTES
    for artifact in reversed(result.artifacts):
        size = Path(artifact).stat().st_size
        if size <= remaining and len(result.previews) < 3:
            result.previews.insert(0, artifact)
            remaining -= size
    result.output = "\n".join(lines)
    return result


PLAYWRIGHT_TEST = ToolSpec(
    "playwright_test", RiskLevel.EXEC, "Exercise the app in fresh headless Chrome contexts and return screenshot evidence.",
    {"url": "app URL", "steps": "ordered objects with an action and optional user. Actions are " +
     ", ".join(f"{action}({', '.join(fields)})" for action, fields in _FIELDS.items()),
     "timeout_sec": "whole scenario timeout, 1–300 (default 60)"}, run_scenario)

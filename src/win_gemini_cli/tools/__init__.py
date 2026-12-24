"""Tool registry combining all Windows OS agentic tools."""

from __future__ import annotations

from ..models import ToolSpec
from .archives import ZIP_LIST
from .browser import BROWSER_TOOLS
from .desktop import DESKTOP_TOOLS
from .documents import DOCUMENT_TOOLS
from .filesystem import FILESYSTEM_TOOLS
from .git_tools import GIT_TOOLS
from .playwright_test import PLAYWRIGHT_TEST
from .shell import SHELL_TOOLS
from .system import SYSTEM_TOOLS
from .test_app import APP_TOOLS
from .web import WEB_TOOLS
from .windows_ui import WINDOWS_UI
from .windows_input import WINDOWS_INPUT


def get_all_tools() -> list[ToolSpec]:
    """Return all registered tools in deterministic catalog order."""
    return [
        *FILESYSTEM_TOOLS,
        ZIP_LIST,
        *DOCUMENT_TOOLS,
        *GIT_TOOLS,
        *SHELL_TOOLS,
        *SYSTEM_TOOLS,
        *DESKTOP_TOOLS,
        *APP_TOOLS,
        PLAYWRIGHT_TEST,
        WINDOWS_UI,
        WINDOWS_INPUT,
        *WEB_TOOLS,
        *BROWSER_TOOLS,
    ]


def get_tool_map() -> dict[str, ToolSpec]:
    """Return mapping of tool name -> ToolSpec."""
    return {spec.name: spec for spec in get_all_tools()}

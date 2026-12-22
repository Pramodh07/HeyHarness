"""Cache-stable system prompt and fixed tool definitions.

Nothing volatile belongs here: dates, task text, skills and meter lines are
appended later in the conversation so the prefix stays byte-identical and the
provider can cache it. The prompt and tool schemas are deliberately compact;
tests enforce a size budget so adding tools or words cannot silently tax every
request.
"""

from __future__ import annotations

import json
import platform
from typing import Any

from .models import FunctionSpec, ToolSpec


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> ToolSpec:
    return ToolSpec(
        function=FunctionSpec(
            name=name,
            description=description,
            parameters={
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            },
        )
    )


_READ = _tool(
    "read",
    "Read numbered lines from a workspace file.",
    {"path": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}},
    ["path"],
)

_EDIT = _tool(
    "edit",
    "Replace exact old text with new; old must match once unless replace_all.",
    {
        "path": {"type": "string"},
        "old": {"type": "string"},
        "new": {"type": "string"},
        "replace_all": {"type": "boolean"},
    },
    ["path", "old", "new"],
)

_SEARCH = _tool(
    "search",
    "Literal text search; omit pattern for a compact symbol map.",
    {
        "pattern": {"type": "string"},
        "glob": {"type": "string"},
        "path": {"type": "string"},
        "max_results": {"type": "integer"},
        "case_sensitive": {"type": "boolean"},
    },
)

_BASH = _tool(
    "bash",
    "Run one shell command in the workspace sandbox.",
    {"cmd": {"type": "string"}, "cwd": {"type": "string"}, "timeout_ms": {"type": "integer"}},
    ["cmd"],
)

_DELEGATE = _tool(
    "delegate",
    "Run a fresh-context sub-agent; returns a short summary.",
    {"task": {"type": "string"}},
    ["task"],
)

_BROKER = _tool(
    "broker",
    "Host-side privileged action using credentials the sandbox never sees.",
    {
        "action": {"type": "string", "enum": ["git_push"]},
        "remote": {"type": "string"},
        "branch": {"type": "string"},
    },
    ["action"],
)

_SKILL = _tool(
    "skill",
    "Load a listed skill's full instructions.",
    {"name": {"type": "string"}},
    ["name"],
)

_SPECS = [_READ, _EDIT, _SEARCH, _BASH, _DELEGATE, _BROKER]
_SKILL_SPECS = [*_SPECS, _SKILL]
_SUBAGENT_SPECS = [_READ, _SEARCH, _BASH]


def _dump(specs: list[ToolSpec]) -> list[dict[str, Any]]:
    return [spec.model_dump(mode="json", exclude_none=True) for spec in specs]


TOOLS: list[dict[str, Any]] = _dump(_SPECS)
TOOLS_WITH_SKILLS: list[dict[str, Any]] = _dump(_SKILL_SPECS)
SUBAGENT_TOOLS: list[dict[str, Any]] = _dump(_SUBAGENT_SPECS)


def tools_for_session(has_skills: bool) -> list[dict[str, Any]]:
    """Return the fixed tool list for a session (skill is lazy/optional)."""
    return TOOLS_WITH_SKILLS if has_skills else TOOLS


def stable_prefix_tokens(system_prompt: str, tools: list[dict[str, Any]] | None = None) -> int:
    """Rough token estimate for the cacheable prefix: system prompt + tools."""
    tools_json = json.dumps(TOOLS if tools is None else tools, ensure_ascii=False)
    return (len(system_prompt) + len(tools_json)) // 4


def build_system_prompt(shell: str, verify: str | None = None, *, skills: bool = False) -> str:
    gate = (
        f"Before finishing, the gate runs `{verify}` in the workspace; fix failures "
        "until it exits 0."
        if verify
        else "No automatic gate; run the cheapest relevant check before finishing."
    )
    skill_line = (
        "- skill: load a listed skill's full instructions on request; the index follows the task.\n"
        if skills
        else ""
    )
    os_name = platform.system() or "Windows"
    return (
        f"You are a coding agent on {os_name}. Work only in the workspace; paths are relative "
        "and anything resolving outside is refused.\n\n"
        "Tools:\n"
        "- read: numbered lines; optional start/end.\n"
        "- edit: replace exact old with new; read first; old must match once unless replace_all.\n"
        "- search: literal text search with glob/path; omit pattern for a compact symbol map.\n"
        f"- bash: one {shell} command for tests, builds and git; direct git push is blocked, "
        "use broker.\n"
        "- delegate: noisy exploration in a fresh context; returns only a short summary.\n"
        "- broker: privileged host-side actions (git_push) with credentials the sandbox "
        "never sees.\n"
        f"{skill_line}"
        "- Long output is capped with a head/tail marker and a `.hx/out/...` path; read or search "
        "that file for the middle.\n\n"
        "Rules:\n"
        f"- {gate}\n"
        "- Prefer read/edit/search over shell one-liners for file changes; keep diffs minimal and "
        "match surrounding style.\n"
        "- If a tool fails, read the error and adapt; do not repeat the same failing call.\n"
        "- Finish with a brief summary and no tool calls."
    )

"""Validation of model-supplied tool arguments before they reach hxd.

The JSON schema in the provider request is advisory: a model (or a malicious
provider response) can send anything. Pydantic models in strict mode reject
wrong types, missing fields, extra keys and out-of-range values here, so the
failures come back to the model as clear error results.
"""

from __future__ import annotations

from pydantic import ValidationError

from .models import (
    BashArgs,
    BrokerArgs,
    DelegateArgs,
    EditArgs,
    ReadArgs,
    SearchArgs,
    SkillArgs,
    ToolArgs,
)

_ARG_MODELS: dict[
    str,
    type[ReadArgs]
    | type[EditArgs]
    | type[BashArgs]
    | type[BrokerArgs]
    | type[SearchArgs]
    | type[DelegateArgs]
    | type[SkillArgs],
] = {
    "read": ReadArgs,
    "edit": EditArgs,
    "bash": BashArgs,
    "broker": BrokerArgs,
    "search": SearchArgs,
    "delegate": DelegateArgs,
    "skill": SkillArgs,
}
KNOWN_TOOLS: frozenset[str] = frozenset(_ARG_MODELS)


class ToolArgsError(ValueError):
    """A tool call's arguments were missing, unknown or had the wrong type."""


def _describe(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"]) or "arguments"
        parts.append(f"{location}: {err['msg']}")
    return "; ".join(parts) or "invalid arguments"


def parse_tool_arguments(name: str, raw_arguments: str) -> ToolArgs:
    """Parse and validate a tool call's raw JSON arguments."""
    model = _ARG_MODELS.get(name)
    if model is None:
        raise ToolArgsError(f"unknown tool '{name}'")
    try:
        return model.model_validate_json(raw_arguments)
    except ValidationError as exc:
        raise ToolArgsError(_describe(exc)) from None

"""Pydantic models for the hxd JSON-RPC protocol, tool I/O and tool schemas.

These are the validation boundary with the Rust binary and with model output:
anything crossing either boundary is parsed through one of these models before
the rest of the harness sees it.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# JSON-RPC 2.0 envelopes (hxd stdio protocol)
# ---------------------------------------------------------------------------


class RpcErrorBody(BaseModel):
    code: int
    message: str


class RpcRequest(BaseModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: int
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


class RpcResponse(BaseModel):
    jsonrpc: str | None = None
    id: int | None = None
    result: dict[str, Any] | None = None
    error: RpcErrorBody | None = None


class HxdInfo(BaseModel):
    """The `ready` notification params / `info` result of hxd."""

    root: str = ""
    backend: str = ""
    shell: str = ""
    max_output_bytes: int = 0
    started_ms: int = 0


# ---------------------------------------------------------------------------
# Tool results returned by hxd
# ---------------------------------------------------------------------------


class ReadResult(BaseModel):
    path: str
    content: str = ""
    start_line: int = 0
    end_line: int = 0
    total_lines: int = 0
    bytes: int = 0
    truncated: bool = False


class EditResult(BaseModel):
    path: str
    replacements: int
    bytes: int = 0


class BashResult(BaseModel):
    exit_code: int = 0
    timed_out: bool = False
    duration_ms: int = 0
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False
    output_files: list[str] = Field(default_factory=list)


class SearchMatch(BaseModel):
    path: str
    line: int = 0
    text: str = ""


class SearchResult(BaseModel):
    matches: list[SearchMatch] = Field(default_factory=list)
    files_scanned: int = 0
    truncated: bool = False


class RepoSymbol(BaseModel):
    line: int = 0
    kind: str = ""
    name: str = ""


class RepoFile(BaseModel):
    path: str
    symbols: list[RepoSymbol] = Field(default_factory=list)


class RepoMapResult(BaseModel):
    files: list[RepoFile] = Field(default_factory=list)
    files_scanned: int = 0
    symbols: int = 0
    truncated: bool = False


# ---------------------------------------------------------------------------
# Tool arguments supplied by the model (strict: no coercion, no extra keys)
# ---------------------------------------------------------------------------


class ReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(min_length=1)
    start: int | None = Field(default=None, ge=1)
    end: int | None = Field(default=None, ge=1)


class EditArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(min_length=1)
    old: str = Field(min_length=1)
    new: str
    replace_all: bool = False


class BashArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    cmd: str = Field(min_length=1)
    cwd: str | None = Field(default=None, min_length=1)
    timeout_ms: int | None = Field(default=None, ge=1)


class BrokerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["git_push"]
    remote: str = Field(default="origin", min_length=1, max_length=100)
    branch: str | None = Field(default=None, min_length=1, max_length=200)


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # Omitted pattern asks for the compact repo map instead of a text search.
    pattern: str | None = Field(default=None, min_length=1, max_length=1000)
    glob: str | None = Field(default=None, min_length=1, max_length=200)
    path: str | None = Field(default=None, min_length=1)
    max_results: int | None = Field(default=None, ge=1, le=500)
    case_sensitive: bool = False


class DelegateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task: str = Field(min_length=1, max_length=4000)


class SkillArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(min_length=1, max_length=100)


ToolArgs = ReadArgs | EditArgs | BashArgs | BrokerArgs | SearchArgs | DelegateArgs | SkillArgs


# ---------------------------------------------------------------------------
# Tool schemas sent to the model (a stable, cacheable prefix)
# ---------------------------------------------------------------------------


class FunctionSpec(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]


class ToolSpec(BaseModel):
    type: Literal["function"] = "function"
    function: FunctionSpec

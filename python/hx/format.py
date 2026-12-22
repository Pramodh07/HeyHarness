"""Render hxd tool results as compact, model-friendly text.

Readable key=value headers beat raw JSON here: newlines stay single characters
instead of being escaped, which saves roughly one token per line.
"""

from __future__ import annotations

from .broker import PushResult
from .models import BashResult, EditResult, ReadResult, RepoMapResult, SearchResult


def format_broker_push(result: PushResult) -> str:
    lines = [f"broker git_push {result.remote} {result.branch}: exit_code={result.exit_code}"]
    if result.output:
        lines.append(result.output)
    return "\n".join(lines)


def format_read(result: ReadResult) -> str:
    if result.total_lines == 0:
        return f"{result.path} (empty file)"
    header = f"{result.path} (lines {result.start_line}-{result.end_line} of {result.total_lines})"
    if result.truncated:
        header += " [truncated: read a smaller range with start/end]"
    return f"{header}\n{result.content}"


def format_edit(result: EditResult) -> str:
    return f"edited {result.path}: {result.replacements} replacement(s), {result.bytes} bytes"


def format_bash(result: BashResult) -> str:
    lines = [
        f"exit_code={result.exit_code} "
        f"timed_out={str(result.timed_out).lower()} "
        f"duration_ms={result.duration_ms}"
    ]
    if result.stdout:
        lines.append("--- stdout ---")
        lines.append(result.stdout.rstrip("\n"))
    if result.stderr:
        lines.append("--- stderr ---")
        lines.append(result.stderr.rstrip("\n"))
    if result.output_files:
        lines.append("full output saved in workspace: " + ", ".join(result.output_files))
    return "\n".join(lines)


def _scope(glob: str | None, path: str | None) -> str:
    parts: list[str] = []
    if glob:
        parts.append(f"glob={glob}")
    if path:
        parts.append(f"path={path}")
    return f" ({', '.join(parts)})" if parts else ""


def format_search(
    result: SearchResult,
    pattern: str,
    glob: str | None = None,
    path: str | None = None,
) -> str:
    header = (
        f'search "{pattern}"{_scope(glob, path)}: {len(result.matches)} match(es) '
        f"in {result.files_scanned} file(s)"
    )
    if result.truncated:
        header += " [truncated: narrow the glob/path or lower max_results]"
    lines = [header]
    lines.extend(f"{match.path}:{match.line}: {match.text}" for match in result.matches)
    return "\n".join(lines)


def format_repo_map(
    result: RepoMapResult,
    glob: str | None = None,
    path: str | None = None,
) -> str:
    header = (
        f"repo map{_scope(glob, path)}: {len(result.files)} file(s), "
        f"{result.symbols} symbol(s) in {result.files_scanned} scanned"
    )
    if result.truncated:
        header += " [truncated: narrow the glob/path]"
    lines = [header]
    for file in result.files:
        symbols = ", ".join(f"{symbol.kind} {symbol.name}:{symbol.line}" for symbol in file.symbols)
        lines.append(f"{file.path}: {symbols}")
    return "\n".join(lines)


def format_error(message: str) -> str:
    return f"ERROR: {message}"

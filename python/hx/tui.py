"""Dependency-free terminal UI for one interactive run.

When the output stream is a TTY the UI uses the alternate screen and redraws
live streamed text, recent activity and cumulative token/cost status. On a
non-TTY stream it degrades to append-only plain output. The CLI calls
`cancel()` during cleanup so Ctrl+C always restores the terminal.
"""

from __future__ import annotations

import shutil
import sys
import textwrap
from typing import TextIO

from .types import RunResult, TurnMetrics, Usage

_ENTER = "\x1b[?1049h\x1b[?25l"
_LEAVE = "\x1b[?25h\x1b[?1049l"
_CLEAR_HOME = "\x1b[2J\x1b[H"


def format_result_summary(result: RunResult) -> str:
    parts = [
        f"ok={result.ok}",
        f"reason={result.reason}",
        f"turns={result.turns}",
        f"tool_calls={result.tool_calls}",
        f"in={result.usage.input_tokens}",
        f"out={result.usage.output_tokens}",
        f"cached={result.usage.cached_share * 100:.0f}%",
        f"cost=${result.cost_usd:.4f}",
        f"duration_ms={result.duration_ms}",
    ]
    if result.model_turns:
        turns = ",".join(f"{name}:{count}" for name, count in result.model_turns.items())
        parts.append(f"models={turns}")
    parts.append(f"escalations={result.escalations}")
    return "[hx] " + " ".join(parts)


def _fit(text: str, width: int) -> str:
    if width <= 0 or len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."


def _safe_text(text: str) -> str:
    """Remove terminal control characters from untrusted text.

    ESC, BEL and other C0/C1 controls are dropped so model or provider output
    cannot move the cursor, clear the alternate screen or emit OSC sequences.
    Newlines stay for plain output; tabs become spaces for stable wrapping.
    """
    out: list[str] = []
    for char in text:
        code = ord(char)
        if char == "\n":
            out.append(char)
        elif char == "\t":
            out.append(" ")
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            continue
        else:
            out.append(char)
    return "".join(out)


def _safe_line(text: str) -> str:
    return _safe_text(text).replace("\n", " ")


def _wrap(text: str, width: int) -> list[str]:
    width = max(1, width)
    return textwrap.wrap(text, width=width) or [""]


class TerminalUI:
    """Renders live progress for one run; safe to call methods idempotently."""

    def __init__(
        self,
        *,
        out: TextIO | None = None,
        interactive: bool | None = None,
        width: int | None = None,
        max_activity: int = 10,
    ) -> None:
        self.out = out if out is not None else sys.stdout
        if interactive is None:
            isatty = getattr(self.out, "isatty", None)
            interactive = bool(isatty()) if callable(isatty) else False
        self.interactive = bool(interactive)
        if width is None:
            width = shutil.get_terminal_size((100, 30)).columns
        self.width = max(20, min(500, int(width)))
        self.max_activity = max(1, max_activity)
        self._active = False
        self._finished = False
        self._stream = ""
        self._activity: list[str] = []
        self._turn = 0
        self._model = ""
        self._usage = Usage()
        self._cost = 0.0
        self._ctx_chars = 0
        self._status = "idle"
        self._line_open = False
        self._printed_delta = False

    @property
    def finished(self) -> bool:
        return self._finished

    def _write(self, text: str) -> None:
        self.out.write(text)
        self.out.flush()

    def start(self, task: str = "") -> None:
        del task
        if self._active or self._finished:
            return
        self._active = True
        self._status = "running"
        if self.interactive:
            self._write(_ENTER)
            self._render()

    def _render(self) -> None:
        if not self.interactive or self._finished:
            return
        self._write(_CLEAR_HOME + "\n".join(self.frame_lines()) + "\n")

    def _append_activity(self, line: str) -> None:
        self._activity.append(line)
        if len(self._activity) > self.max_activity:
            del self._activity[: -self.max_activity]

    def _plain_newline(self) -> None:
        if self._line_open:
            self._write("\n")
            self._line_open = False

    def _commit_stream(self, turn: int) -> None:
        raw = self._stream
        self._stream = ""
        text = " ".join(raw.split())
        if not text:
            return
        preview = _fit(text, 160)
        self._append_activity(f"[turn {turn}] assistant: {preview}")

    def on_delta(self, text: str) -> None:
        if self._finished or not text:
            return
        safe = _safe_text(text)
        if not safe:
            return
        if not self._active:
            self.start()
        self._stream += safe
        self._printed_delta = True
        if self.interactive:
            self._render()
        else:
            self._write(safe)
            self._line_open = not safe.endswith("\n")

    def on_event(self, line: str) -> None:
        if self._finished or not line:
            return
        safe = _safe_line(line)
        if not safe:
            return
        self._append_activity(safe)
        if self.interactive:
            self._render()
        else:
            self._plain_newline()
            self._write(safe + "\n")

    def on_turn(self, metrics: TurnMetrics) -> None:
        if self._finished:
            return
        if self.interactive:
            self._commit_stream(metrics.turn)
        else:
            self._plain_newline()
            self._stream = ""
        self._turn = metrics.turn
        self._model = metrics.model
        self._usage = Usage(
            input_tokens=metrics.cumulative.input_tokens,
            output_tokens=metrics.cumulative.output_tokens,
            cached_tokens=metrics.cumulative.cached_tokens,
        )
        self._cost = metrics.total_cost_usd
        self._ctx_chars = metrics.context_chars
        if self.interactive:
            self._render()

    def frame_lines(self) -> list[str]:
        cached_share = self._usage.cached_share * 100
        lines = [
            f"HeyHarness  model={self._model or '-'}  turns={self._turn}  status={self._status}",
            f"in={self._usage.input_tokens} out={self._usage.output_tokens} "
            f"cached={cached_share:.0f}%  cost=${self._cost:.4f}  ctx={self._ctx_chars}",
            "-" * min(self.width, 60),
        ]
        for line in self._activity:
            lines.append(_fit(line, self.width))
        if self._stream:
            lines.append("")
            wrapped = _wrap(self._stream, self.width - 2)
            for line in wrapped[-8:]:
                lines.append("| " + line)
        lines.append("")
        lines.append("Ctrl+C to cancel")
        return [_fit(line, self.width) for line in lines]

    def finish(self, result: RunResult) -> None:
        if self._finished:
            return
        self._finished = True
        self._active = False
        self._status = "done" if result.ok else f"failed ({result.reason})"
        summary = _safe_text(format_result_summary(result))
        text = _safe_text(result.text)
        if self.interactive:
            self._write(_LEAVE)
            if text:
                self._write(text if text.endswith("\n") else text + "\n")
        else:
            self._plain_newline()
            if not self._printed_delta and text:
                self._write(text if text.endswith("\n") else text + "\n")
        self._write(summary + "\n")

    def cancel(self) -> None:
        if self._finished:
            return
        self._finished = True
        self._active = False
        self._status = "cancelled"
        if self.interactive:
            self._write(_LEAVE)
        else:
            self._plain_newline()
        self._write("[hx] cancelled\n")

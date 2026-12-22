"""Output capping for tool results entering the context window.

Mirrors ``hxd``'s cap.rs: keep 70% head and 30% tail, drop the middle and
leave a marker counting omitted lines (or characters when the dropped text has
no line breaks).
"""

from __future__ import annotations

HEAD_PCT = 70
MIN_LIMIT = 64


def omitted_description(omitted_chars: int, omitted_lines: int) -> str:
    if omitted_lines > 0:
        plural = "" if omitted_lines == 1 else "s"
        return f"{omitted_lines} line{plural}"
    return f"{omitted_chars} chars (no line breaks)"


def cap_text(text: str, limit: int, hint: str = "") -> tuple[str, int]:
    """Return (capped_text, omitted_chars)."""
    limit = max(limit, MIN_LIMIT)
    if len(text) <= limit:
        return text, 0
    head_len = limit * HEAD_PCT // 100
    tail_len = limit - head_len
    head = text[:head_len]
    tail = text[-tail_len:] if tail_len else ""
    omitted_text = text[head_len : len(text) - tail_len if tail_len else len(text)]
    omitted = len(text) - len(head) - len(tail)
    amount = omitted_description(omitted, omitted_text.count("\n"))
    marker = f"\n[hx: {amount} omitted{hint}]\n"
    return f"{head}{marker}{tail}", omitted

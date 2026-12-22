"""Terminal UI tests using in-memory streams (no real terminal required)."""

from __future__ import annotations

import io

from hx.tui import TerminalUI
from hx.types import RunResult, TurnMetrics, Usage


def _metrics(turn: int = 1, cumulative: Usage | None = None) -> TurnMetrics:
    usage = Usage(input_tokens=100, output_tokens=20, cached_tokens=40)
    return TurnMetrics(
        turn=turn,
        model="reply-model",
        requested_model="requested-model",
        usage=usage,
        cumulative=cumulative or Usage(input_tokens=100, output_tokens=20, cached_tokens=40),
        cost_usd=0.0012,
        total_cost_usd=0.0012,
        context_chars=432,
        elapsed_ms=150,
        tool_calls=("read",),
    )


def test_tui_interactive_frame_shows_stream_activity_and_status():
    out = io.StringIO()
    ui = TerminalUI(out=out, interactive=True, width=80)
    ui.start("fix it")
    assert "\x1b[?1049h" in out.getvalue()
    assert "\x1b[?25l" in out.getvalue()

    ui.on_delta("Hello ")
    ui.on_delta("world")
    frame = "\n".join(ui.frame_lines())
    assert "HeyHarness" in frame
    assert "status=running" in frame
    assert "Hello world" in frame
    assert "Ctrl+C to cancel" in frame

    ui.on_turn(_metrics())
    ui.on_event("[turn 1] 1 tool call(s): read")
    frame = "\n".join(ui.frame_lines())
    assert "assistant: Hello world" in frame
    assert "1 tool call(s): read" in frame
    assert "model=reply-model" in frame
    assert "turns=1" in frame
    assert "in=100" in frame
    assert "out=20" in frame
    assert "cached=40%" in frame
    assert "cost=$0.0012" in frame
    assert "ctx=432" in frame

    result = RunResult(
        ok=True,
        text="Final answer.",
        reason="done",
        turns=1,
        usage=Usage(input_tokens=100, output_tokens=20, cached_tokens=40),
        cost_usd=0.0012,
        tool_calls=1,
        duration_ms=300,
        model_turns={"cheap": 1},
        escalations=0,
    )
    ui.finish(result)
    captured = out.getvalue()
    assert captured.endswith(
        "Final answer.\n"
        "[hx] ok=True reason=done turns=1 tool_calls=1 in=100 out=20 "
        "cached=40% cost=$0.0012 duration_ms=300 models=cheap:1 escalations=0\n"
    )
    assert "\x1b[?1049l" in captured
    assert "\x1b[?25h" in captured
    # Finishing twice must not print the result again.
    before = out.getvalue()
    ui.finish(result)
    assert out.getvalue() == before


def test_tui_non_tty_streams_plain_text_events_and_one_final_summary():
    out = io.StringIO()
    ui = TerminalUI(out=out, interactive=False)
    ui.start("x")
    ui.on_delta("partial")
    ui.on_turn(_metrics())
    ui.on_event("[turn 1] gate FAILED")
    ui.on_delta("final")
    result = RunResult(
        ok=False,
        text="final",
        reason="max_turns",
        turns=2,
        usage=Usage(input_tokens=200, output_tokens=40, cached_tokens=80),
        cost_usd=0.0024,
    )
    ui.finish(result)
    text = out.getvalue()
    assert "\x1b[" not in text
    assert "partial" in text
    assert "[turn 1] gate FAILED" in text
    assert text.count("final") == 1
    assert "[hx] ok=False reason=max_turns turns=2 tool_calls=0" in text
    assert "cost=$0.0024" in text


def test_tui_cancel_restores_terminal_and_is_idempotent():
    out = io.StringIO()
    ui = TerminalUI(out=out, interactive=True, width=60)
    ui.start("x")
    ui.on_delta("working")
    ui.cancel()
    text = out.getvalue()
    assert "\x1b[?25h\x1b[?1049l" in text
    assert text.endswith("[hx] cancelled\n")
    before = out.getvalue()
    ui.cancel()
    ui.finish(
        RunResult(
            ok=False,
            text="",
            reason="cancelled",
            turns=1,
            usage=Usage(),
            cost_usd=0.0,
        )
    )
    assert out.getvalue() == before


def test_tui_strips_terminal_control_sequences_from_untrusted_text():
    out = io.StringIO()
    ui = TerminalUI(out=out, interactive=True, width=80)
    ui.start("x")
    ui.on_delta("ok\x1b[2J\x1b]52;c;bad\x07end")
    ui.on_event("line\x1b[31mred\x07")
    frame = "\n".join(ui.frame_lines())
    assert "\x1b" not in frame and "\x07" not in frame
    assert "ok[2J]52;c;badend" in frame
    assert "line[31mred" in frame

    plain = io.StringIO()
    streamed = TerminalUI(out=plain, interactive=False)
    streamed.start("x")
    streamed.on_delta("x\x1b[31mred")
    assert plain.getvalue() == "x[31mred"

    finished = io.StringIO()
    final = TerminalUI(out=finished, interactive=False)
    final.start("x")
    final.finish(
        RunResult(
            ok=True,
            text="y\x1b[2Jz",
            reason="done",
            turns=1,
            usage=Usage(),
            cost_usd=0.0,
        )
    )
    assert "\x1b" not in finished.getvalue()
    assert "y[2Jz" in finished.getvalue()


def test_tui_frame_wraps_long_text_and_caps_activity():
    out = io.StringIO()
    ui = TerminalUI(out=out, interactive=True, width=40, max_activity=3)
    ui.start("x")
    for index in range(5):
        ui.on_event(f"event-{index}-" + "x" * 80)
    ui.on_delta("word " * 30)
    frame = "\n".join(ui.frame_lines())
    assert "event-0" not in frame and "event-1" not in frame
    assert "event-2" in frame and "event-4" in frame
    assert all(len(line) <= 40 for line in ui.frame_lines())
    assert "word" in frame

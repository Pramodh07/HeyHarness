from hx.context import Context
from hx.types import Reply, ToolCall, Usage


def test_history_is_append_only_and_openai_shaped():
    ctx = Context("SYS", max_result_chars=1000)
    ctx.append_user("do the thing")
    ctx.append_assistant(
        Reply(
            text="checking",
            tool_calls=[
                ToolCall(id="c1", name="read", raw_arguments='{"path":"a"}'),
            ],
            usage=Usage(),
        )
    )
    ctx.append_tool_result("c1", "     1| hi\n")
    assert [m["role"] for m in ctx.messages] == ["system", "user", "assistant", "tool"]
    call = ctx.messages[2]["tool_calls"][0]
    assert call == {
        "id": "c1",
        "type": "function",
        "function": {"name": "read", "arguments": '{"path":"a"}'},
    }
    assert ctx.messages[3] == {"role": "tool", "tool_call_id": "c1", "content": "     1| hi\n"}


def test_assistant_text_reply_has_no_tool_calls_key():
    ctx = Context("SYS")
    ctx.append_assistant(Reply(text="done", tool_calls=[], usage=Usage()))
    assert ctx.messages[-1] == {"role": "assistant", "content": "done"}


def test_tool_results_are_capped_before_entering_context():
    ctx = Context("SYS", max_result_chars=100)
    ctx.append_tool_result("c1", "x" * 1000)
    content = ctx.messages[-1]["content"]
    assert len(content) < 250
    assert "chars (no line breaks) omitted" in content
    assert ctx.pruned_chars == 900
    assert ctx.tool_results == 1


def test_tool_results_include_full_output_hint_when_given():
    ctx = Context("SYS", max_result_chars=100)
    ctx.append_tool_result("c1", "x" * 1000, ", full output at .hx/out/1.log")
    content = ctx.messages[-1]["content"]
    assert "chars (no line breaks) omitted, full output at .hx/out/1.log" in content


def test_usage_accumulates_and_cached_share_is_reported():
    ctx = Context("SYS")
    ctx.record_usage(Usage(input_tokens=100, output_tokens=10, cached_tokens=50))
    ctx.record_usage(Usage(input_tokens=100, output_tokens=10, cached_tokens=50))
    assert (ctx.usage.input_tokens, ctx.usage.output_tokens, ctx.usage.cached_tokens) == (
        200,
        20,
        100,
    )
    assert ctx.usage.cached_share == 0.5
    assert ctx.calls == 2
    assert "ctx_chars=" in ctx.summary()


def test_size_chars_counts_content_and_tool_arguments():
    ctx = Context("SYS")
    ctx.append_user("abcd")
    ctx.append_assistant(
        Reply(
            text="",
            tool_calls=[ToolCall(id="c", name="bash", raw_arguments='{"cmd":"ls"}')],
            usage=Usage(),
        )
    )
    assert ctx.size_chars() == 3 + 4 + len('{"cmd":"ls"}')

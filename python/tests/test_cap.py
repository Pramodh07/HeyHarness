from hx.cap import cap_text


def test_short_text_is_untouched():
    assert cap_text("hello", 100) == ("hello", 0)


def test_long_text_keeps_head_and_tail_with_marker():
    text = "a" * 500 + "MIDDLE" + "z" * 500
    capped, omitted = cap_text(text, 200, "; narrow the query")
    assert omitted == len(text) - 200
    # 70% head, 30% tail of the 200-char budget.
    assert capped.startswith("a" * 140)
    assert capped.endswith("z" * 60)
    assert "MIDDLE" not in capped
    assert "chars (no line breaks) omitted; narrow the query" in capped


def test_marker_counts_omitted_lines_when_there_are_line_breaks():
    text = "line\n" * 100
    capped, omitted = cap_text(text, 200, "; full output at out.log")
    assert omitted > 0
    assert "lines omitted; full output at out.log" in capped
    assert "no line breaks" not in capped
    single_text = "x" * 50 + "\n" + "y" * 100
    single = cap_text(single_text, 64, "")
    assert single[1] > 0
    assert "1 line omitted" in single[0]


def test_limit_is_clamped_to_a_minimum():
    capped, omitted = cap_text("x" * 1000, 10)
    assert omitted > 0
    assert "omitted" in capped
    assert len(capped) < 200


def test_exact_limit_is_not_truncated():
    text = "x" * 64
    assert cap_text(text, 64) == (text, 0)

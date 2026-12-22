from hx.format import (
    format_bash,
    format_edit,
    format_error,
    format_read,
    format_repo_map,
    format_search,
)
from hx.models import (
    BashResult,
    EditResult,
    ReadResult,
    RepoFile,
    RepoMapResult,
    RepoSymbol,
    SearchMatch,
    SearchResult,
)


def test_format_read_lists_header_and_numbered_lines():
    out = format_read(
        ReadResult(
            path="src/a.py",
            content="     1| x = 1\n",
            start_line=1,
            end_line=1,
            total_lines=3,
        )
    )
    assert out == "src/a.py (lines 1-1 of 3)\n     1| x = 1\n"


def test_format_read_empty_and_truncated():
    assert format_read(ReadResult(path="e.txt", content="", total_lines=0)) == (
        "e.txt (empty file)"
    )
    out = format_read(
        ReadResult(
            path="b.txt",
            content="     1| x\n[hxd: 10 lines omitted, full output at .hx/out/1.log]",
            start_line=1,
            end_line=9,
            total_lines=90,
            truncated=True,
        )
    )
    assert "[truncated" in out.splitlines()[0]


def test_format_edit_is_one_line():
    assert (
        format_edit(EditResult(path="a.py", replacements=1, bytes=42))
        == "edited a.py: 1 replacement(s), 42 bytes"
    )


def test_format_bash_includes_sections_and_saved_files():
    out = format_bash(
        BashResult(
            exit_code=2,
            timed_out=False,
            duration_ms=15,
            stdout="out\n",
            stderr="err\n",
            output_files=[".hx/out/1.log"],
        )
    )
    assert out == (
        "exit_code=2 timed_out=false duration_ms=15\n"
        "--- stdout ---\nout\n--- stderr ---\nerr\n"
        "full output saved in workspace: .hx/out/1.log"
    )


def test_format_bash_minimal_and_timeout():
    out = format_bash(BashResult(exit_code=124, timed_out=True, duration_ms=1000))
    assert out == "exit_code=124 timed_out=true duration_ms=1000"


def test_format_search_lists_capped_matches():
    out = format_search(
        SearchResult(
            matches=[
                SearchMatch(path="src/a.py", line=3, text="needle here"),
                SearchMatch(path="src/b.py", line=9, text="needle too"),
            ],
            files_scanned=5,
            truncated=True,
        ),
        "needle",
        glob="*.py",
        path="src",
    )
    assert out == (
        'search "needle" (glob=*.py, path=src): 2 match(es) in 5 file(s) '
        "[truncated: narrow the glob/path or lower max_results]\n"
        "src/a.py:3: needle here\n"
        "src/b.py:9: needle too"
    )
    assert format_search(SearchResult(), "x") == 'search "x": 0 match(es) in 0 file(s)'


def test_format_repo_map_is_one_line_per_file():
    out = format_repo_map(
        RepoMapResult(
            files=[
                RepoFile(
                    path="src/a.py",
                    symbols=[
                        RepoSymbol(line=1, kind="class", name="A"),
                        RepoSymbol(line=4, kind="def", name="run"),
                    ],
                )
            ],
            files_scanned=2,
            symbols=2,
            truncated=True,
        )
    )
    assert out == (
        "repo map: 1 file(s), 2 symbol(s) in 2 scanned [truncated: narrow the glob/path]\n"
        "src/a.py: class A:1, def run:4"
    )


def test_format_error():
    assert format_error("nope") == "ERROR: nope"

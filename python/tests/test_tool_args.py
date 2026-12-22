import json
from typing import Any

import pytest
from hx.models import (
    BashArgs,
    BrokerArgs,
    DelegateArgs,
    EditArgs,
    ReadArgs,
    SearchArgs,
    SkillArgs,
)
from hx.tools import ToolArgsError, parse_tool_arguments


def parse(name: str, args: object) -> object:
    return parse_tool_arguments(name, json.dumps(args))


def test_read_accepts_path_and_optional_range():
    first = parse("read", {"path": "a.txt"})
    assert isinstance(first, ReadArgs)
    assert (first.path, first.start, first.end) == ("a.txt", None, None)
    ranged = parse("read", {"path": "a.txt", "start": 2, "end": 5})
    assert isinstance(ranged, ReadArgs)
    assert (ranged.path, ranged.start, ranged.end) == ("a.txt", 2, 5)


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"path": ""},
        {"path": 3},
        {"path": "a.txt", "start": 0},
        {"path": "a.txt", "start": "2"},
        {"path": "a.txt", "start": True},
        {"path": "a.txt", "end": -1},
        {"path": "a.txt", "extra": 1},
    ],
)
def test_read_rejects_bad_arguments(args: dict[str, Any]):
    with pytest.raises(ToolArgsError):
        parse("read", args)


def test_edit_allows_empty_new_and_checks_types():
    parsed = parse("edit", {"path": "a.txt", "old": "x", "new": ""})
    assert isinstance(parsed, EditArgs)
    assert (parsed.path, parsed.old, parsed.new, parsed.replace_all) == (
        "a.txt",
        "x",
        "",
        False,
    )
    with pytest.raises(ToolArgsError):
        parse("edit", {"path": "a.txt", "old": "x", "new": "y", "replace_all": "yes"})
    with pytest.raises(ToolArgsError):
        parse("edit", {"path": "a.txt", "old": "", "new": "y"})
    with pytest.raises(ToolArgsError):
        parse("edit", {"path": "a.txt", "old": "x"})
    with pytest.raises(ToolArgsError):
        parse("edit", {"path": "a.txt", "old": "x", "new": None})


def test_bash_defaults_and_validation():
    parsed = parse("bash", {"cmd": "ls"})
    assert isinstance(parsed, BashArgs)
    assert (parsed.cmd, parsed.cwd, parsed.timeout_ms) == ("ls", None, None)
    with pytest.raises(ToolArgsError):
        parse("bash", {"cmd": "ls", "timeout_ms": 0})
    with pytest.raises(ToolArgsError):
        parse("bash", {"cmd": ""})
    with pytest.raises(ToolArgsError):
        parse("bash", {"cmd": "ls", "cwd": 5})


def test_broker_defaults_and_validation():
    parsed = parse("broker", {"action": "git_push"})
    assert isinstance(parsed, BrokerArgs)
    assert (parsed.action, parsed.remote, parsed.branch) == ("git_push", "origin", None)
    full = parse(
        "broker",
        {"action": "git_push", "remote": "upstream", "branch": "feature/x"},
    )
    assert isinstance(full, BrokerArgs)
    assert (full.remote, full.branch) == ("upstream", "feature/x")
    for bad in [
        {},
        {"action": "delete_repo"},
        {"action": "git_push", "remote": ""},
        {"action": "git_push", "branch": ""},
        {"action": "git_push", "extra": 1},
        {"action": "git_push", "remote": 3},
    ]:
        with pytest.raises(ToolArgsError):
            parse("broker", bad)


def test_search_defaults_and_validation():
    parsed = parse("search", {"pattern": "needle"})
    assert isinstance(parsed, SearchArgs)
    assert (parsed.pattern, parsed.glob, parsed.path, parsed.max_results) == (
        "needle",
        None,
        None,
        None,
    )
    assert parsed.case_sensitive is False

    map_args = parse("search", {"glob": "*.py", "max_results": 10})
    assert isinstance(map_args, SearchArgs)
    assert map_args.pattern is None and map_args.glob == "*.py" and map_args.max_results == 10

    exact = parse("search", {"pattern": "Needle", "path": "src", "case_sensitive": True})
    assert isinstance(exact, SearchArgs)
    assert exact.path == "src" and exact.case_sensitive is True

    for bad in [
        {"pattern": ""},
        {"pattern": "x" * 1001},
        {"glob": ""},
        {"max_results": 0},
        {"max_results": 501},
        {"case_sensitive": "yes"},
        {"extra": 1},
    ]:
        with pytest.raises(ToolArgsError):
            parse("search", bad)


def test_delegate_and_skill_validation():
    delegated = parse("delegate", {"task": "find the failing test"})
    assert isinstance(delegated, DelegateArgs)
    assert delegated.task == "find the failing test"
    for bad in [{}, {"task": ""}, {"task": "x" * 4001}, {"task": 3}]:
        with pytest.raises(ToolArgsError):
            parse("delegate", bad)

    skill = parse("skill", {"name": "review"})
    assert isinstance(skill, SkillArgs)
    assert skill.name == "review"
    for bad in [{}, {"name": ""}, {"name": 3}, {"name": "x" * 101}, {"extra": True}]:
        with pytest.raises(ToolArgsError):
            parse("skill", bad)


def test_unknown_tool_and_malformed_json_are_rejected():
    with pytest.raises(ToolArgsError, match="unknown tool 'mystery'"):
        parse("mystery", {"a": 1})
    with pytest.raises(ToolArgsError):
        parse_tool_arguments("read", "{not json")
    with pytest.raises(ToolArgsError):
        parse_tool_arguments("read", "[1, 2]")

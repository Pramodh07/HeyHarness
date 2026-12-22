"""End-to-end tests: the real Python loop driving the real hxd binary.

Skipped automatically when the Rust binary has not been built
(``cargo build`` in rust/hxd).
"""

from __future__ import annotations

import asyncio

import pytest
from helpers import FakeGateway, make_reply
from hx.hxd import HxdClient, RpcError, resolve_binary
from hx.loop import Harness
from hx.prompt import build_system_prompt
from hx.verifier import Verifier

DENIED = -32001


def _binary():
    try:
        return resolve_binary()
    except FileNotFoundError as exc:
        pytest.skip(str(exc))


def run(coro):
    return asyncio.run(coro)


def test_real_hxd_read_edit_bash_roundtrip(tmp_path):
    binary = _binary()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("hello bug\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")

    async def scenario():
        hxd = await HxdClient.start(binary, ws, backend="identity")
        try:
            assert hxd.info.backend == "windows-identity"
            assert hxd.info.root

            # read + bash roundtrip
            r = await hxd.read("hello.txt")
            assert r.total_lines == 1
            b = await hxd.bash("printf 'hi %s' from-bash")
            assert b.exit_code == 0 and b.stdout == "hi from-bash"

            # path policy is enforced by hxd, not just by the model
            with pytest.raises(RpcError) as info:
                await hxd.read("../outside.txt")
            assert info.value.code == -32001
            with pytest.raises(RpcError):
                await hxd.bash("echo x", cwd="..")
            with pytest.raises(RpcError) as info:
                await hxd.edit("../outside.txt", "secret", "pwned")
            assert info.value.code == -32001
            assert outside.read_text(encoding="utf-8") == "secret\n"

            # edit requires a unique match
            await hxd.edit("hello.txt", "bug", "fixed")
            assert (ws / "hello.txt").read_text(encoding="utf-8") == "hello fixed\n"
            with pytest.raises(RpcError) as info:
                await hxd.edit("hello.txt", "nope", "x")
            assert info.value.code == -32000
            with pytest.raises(RpcError):
                await hxd.call("no_such_method", {})
        finally:
            await hxd.close()

    run(scenario())


def test_real_hxd_search_and_repo_map_roundtrip(tmp_path):
    binary = _binary()
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text(
        "class Greeter:\n    def greet(self):\n        return 'needle'\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside.py"
    outside.write_text("needle outside\n", encoding="utf-8")

    async def scenario():
        hxd = await HxdClient.start(binary, ws, backend="identity")
        try:
            found = await hxd.search("needle", glob="*.py")
            assert [(match.path, match.line) for match in found.matches] == [("src/app.py", 3)]
            assert found.files_scanned == 1
            no_case = await hxd.search("NEEDLE", glob="src/**/*.py", case_sensitive=True)
            assert no_case.matches == []

            tree = await hxd.repo_map()
            assert [file.path for file in tree.files] == ["src/app.py"]
            assert [(s.kind, s.name, s.line) for s in tree.files[0].symbols] == [
                ("class", "Greeter", 1),
                ("def", "greet", 2),
            ]

            with pytest.raises(RpcError) as info:
                await hxd.search("needle", path="../outside.py")
            assert info.value.code == DENIED
            with pytest.raises(RpcError) as info:
                await hxd.repo_map(path="../")
            assert info.value.code == DENIED
        finally:
            await hxd.close()

    run(scenario())


def test_real_hxd_caps_output_and_spills_a_readable_file(tmp_path):
    binary = _binary()
    ws = tmp_path / "ws"
    ws.mkdir()

    async def scenario():
        hxd = await HxdClient.start(binary, ws, backend="identity", max_output=512)
        try:
            r = await hxd.bash("seq 1 4000")
            assert r.exit_code == 0
            assert r.truncated is True
            assert "lines omitted, full output at .hx/out/" in r.stdout
            assert len(r.output_files) == 1
            assert r.output_files[0].startswith(".hx/out/")
            full = await hxd.read(r.output_files[0])
            assert full.total_lines == 4000

            t = await hxd.bash("sleep 30", timeout_ms=1000)
            assert t.timed_out is True
            assert t.exit_code == 124
        finally:
            await hxd.close()

    run(scenario())


def test_full_loop_fixes_a_failing_check_and_passes_the_gate(tmp_path):
    binary = _binary()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("hello bug\n", encoding="utf-8")

    async def scenario():
        hxd = await HxdClient.start(binary, ws, backend="identity")
        try:
            gw = FakeGateway(
                [
                    # Turn 1: the model claims success before changing anything.
                    make_reply("It is fixed already."),
                    # Turn 2 (after the gate failure was fed back): read + edit in parallel.
                    make_reply(
                        calls=[
                            ("read", {"path": "hello.txt"}),
                            ("edit", {"path": "hello.txt", "old": "bug", "new": "fixed"}),
                        ]
                    ),
                    make_reply("Replaced 'bug' with 'fixed' in hello.txt."),
                ]
            )
            verifier = Verifier(hxd, "grep -q fixed hello.txt")
            harness = Harness(
                gateway=gw,
                hxd=hxd,
                system_prompt=build_system_prompt(hxd.info.shell, "grep -q fixed hello.txt"),
                model="fake",
                max_turns=5,
                verifier=verifier,
            )
            result = await harness.run("Make the gate pass.")
            assert result.ok, result.reason
            assert result.reason == "done"
            assert result.turns == 3
            assert (ws / "hello.txt").read_text(encoding="utf-8") == "hello fixed\n"
            # Turn 2 saw the gate failure as a user message.
            turn2_messages = gw.requests[1]
            assert turn2_messages[-1]["role"] == "user"
            assert "Verification gate" in turn2_messages[-1]["content"]
            # Tool result for edit made it back into the context of turn 3.
            turn3_roles = [m["role"] for m in gw.requests[2]]
            assert turn3_roles.count("tool") == 2
        finally:
            await hxd.close()

    run(scenario())


def test_hxd_start_reports_missing_binary(tmp_path):
    async def scenario():
        with pytest.raises(RpcError):
            await HxdClient.start(tmp_path / "does-not-exist.exe", tmp_path)

    run(scenario())

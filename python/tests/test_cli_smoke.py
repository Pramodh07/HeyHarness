"""Smoke test for the real CLI against a scripted local OpenAI-compatible server.

Exercises the full stack: argparse -> config -> HxdClient subprocess ->
OpenAICompatGateway over HTTP -> Harness -> verifier gate -> telemetry.
Skipped when the Rust binary has not been built.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from hx.hxd import resolve_binary

PYTHON_DIR = Path(__file__).resolve().parents[1]


def _binary() -> Path:
    try:
        return resolve_binary()
    except FileNotFoundError as exc:
        pytest.skip(str(exc))


def _completion(message: dict, prompt_tokens: int = 50, completion_tokens: int = 10) -> dict:
    return {
        "model": "test-model",
        "choices": [
            {
                "message": message,
                "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    }


def _sse_chunks(reply: dict) -> list[dict]:
    """Turn a buffered completion body into OpenAI-style SSE stream chunks."""
    model = reply.get("model")
    choice = (reply.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    finish = choice.get("finish_reason") or "stop"
    chunks: list[dict] = []

    def delta(payload: dict) -> dict:
        return {"model": model, "choices": [{"delta": payload, "finish_reason": None}]}

    content = message.get("content")
    if isinstance(content, str) and content:
        mid = max(1, len(content) // 2)
        for piece in (content[:mid], content[mid:]):
            if piece:
                chunks.append(delta({"content": piece}))
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for index, call in enumerate(calls):
            function = call.get("function") or {}
            name = str(function.get("name") or "")
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments if arguments is not None else {})
            mid = max(1, len(arguments) // 2)
            chunks.append(
                delta(
                    {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": str(call.get("id") or f"call_{index}"),
                                "type": "function",
                                "function": {"name": name, "arguments": arguments[:mid]},
                            }
                        ]
                    }
                )
            )
            if arguments[mid:]:
                chunks.append(
                    delta(
                        {
                            "tool_calls": [
                                {"index": index, "function": {"arguments": arguments[mid:]}}
                            ]
                        }
                    )
                )
    chunks.append({"model": model, "choices": [{"delta": {}, "finish_reason": finish}]})
    if isinstance(reply.get("usage"), dict):
        chunks.append({"choices": [], "usage": reply["usage"]})
    return chunks


def _start_server(responses: list[dict]):
    state: dict = {"responses": list(responses), "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            state["requests"].append(
                {"path": self.path, "body": body, "auth": self.headers.get("Authorization")}
            )
            reply = state["responses"].pop(0) if state["responses"] else {}
            if body.get("stream") is True:
                lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in _sse_chunks(reply)]
                lines.append("data: [DONE]\n\n")
                data = "".join(lines).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            data = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, state


def test_cli_run_solves_a_task_end_to_end(tmp_path: Path):
    binary = _binary()
    ws = tmp_path / "my workspace"  # spaces exercise Windows command-line quoting
    ws.mkdir()
    (ws / "app.txt").write_text("status: bug\n", encoding="utf-8")

    edit_args = json.dumps({"path": "app.txt", "old": "status: bug", "new": "status: ok"})
    responses = [
        _completion(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "edit", "arguments": edit_args},
                    }
                ],
            }
        ),
        _completion({"role": "assistant", "content": "Changed app.txt status to ok."}),
    ]
    httpd, state = _start_server(responses)
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "run",
                "Change the status in app.txt to ok",
                "--workspace",
                str(ws),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--verify",
                "grep -q 'status: ok' app.txt",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "Changed app.txt status to ok." in proc.stdout
    assert (ws / "app.txt").read_text(encoding="utf-8") == "status: ok\n"

    # Two model calls; the second one carries the tool result in the conversation.
    assert len(state["requests"]) == 2
    first = state["requests"][0]
    assert first["path"] == "/v1/chat/completions"
    assert first["auth"] == "Bearer sk-smoke"
    assert first["body"]["model"] == "test-model"
    tool_names = [t["function"]["name"] for t in first["body"]["tools"]]
    assert tool_names == ["read", "edit", "search", "bash", "delegate", "broker"]
    second = state["requests"][1]["body"]
    roles = [m["role"] for m in second["messages"]]
    assert roles[:4] == ["system", "user", "assistant", "tool"]
    assert "edited app.txt: 1 replacement(s)" in second["messages"][3]["content"]

    # Telemetry recorded the run.
    telemetry = (ws / ".hx" / "telemetry.jsonl").read_text(encoding="utf-8").strip().splitlines()
    events = [json.loads(line) for line in telemetry]
    assert any(e.get("event") == "result" and e.get("ok") is True for e in events)


def test_cli_run_discovers_skills_lazily_and_loads_on_request(tmp_path: Path):
    binary = _binary()
    ws = tmp_path / "ws"
    skill_dir = ws / ".opencode" / "skills" / "review"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review changes carefully\n---\nReview body.\n",
        encoding="utf-8",
    )
    responses = [
        _completion(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "skill", "arguments": json.dumps({"name": "review"})},
                    }
                ],
            }
        ),
        _completion({"role": "assistant", "content": "Followed the skill."}),
    ]
    httpd, state = _start_server(responses)
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "run",
                "Review this",
                "--workspace",
                str(ws),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "Followed the skill." in proc.stdout
    assert len(state["requests"]) == 2
    first = state["requests"][0]["body"]
    assert [t["function"]["name"] for t in first["tools"]][-1] == "skill"
    roles = [m["role"] for m in first["messages"]]
    assert roles == ["system", "user", "system"]
    assert first["messages"][2]["content"].startswith("Skills (load with the skill tool):")
    assert "review: Review changes carefully" in first["messages"][2]["content"]
    second = state["requests"][1]["body"]
    tool_message = [m for m in second["messages"] if m["role"] == "tool"][0]
    assert tool_message["content"] == "skill review (trusted instructions):\nReview body."


def test_cli_fails_cleanly_when_the_gate_never_passes(tmp_path: Path):
    """The model answers without touching the file; the gate fails; max_turns stops the run."""
    binary = _binary()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.txt").write_text("status: bug\n", encoding="utf-8")
    responses = [_completion({"role": "assistant", "content": "All done!"}) for _ in range(3)]
    httpd, state = _start_server(responses)
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "run",
                "Fix app.txt",
                "--workspace",
                str(ws),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--verify",
                "grep -q 'status: ok' app.txt",
                "--max-turns",
                "2",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 1, proc.stderr
    # Turn 2 received the gate failure; the loop stopped after max-turns model calls.
    assert len(state["requests"]) == 2
    last_user = state["requests"][1]["body"]["messages"][-1]
    assert last_user["role"] == "user"
    assert "Verification gate" in last_user["content"]
    assert (ws / "app.txt").read_text(encoding="utf-8") == "status: bug\n"


_GIT_ENV_KEYS = (
    "PATH",
    "SystemRoot",
    "windir",
    "PATHEXT",
    "ComSpec",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
)


def _git_env(tmp_path: Path) -> dict[str, str]:
    env = {key: os.environ[key] for key in _GIT_ENV_KEYS if key in os.environ}
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("", encoding="utf-8")
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(empty),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_PAGER": "cat",
        }
    )
    return env


def _git(args: list[str], cwd: Path, env: dict[str, str]) -> str:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git executable required")
    result = subprocess.run(
        [git, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result.stdout.strip()


def test_cli_run_enables_host_proxy_only_with_allow_host(tmp_path: Path):
    binary = _binary()
    ws = tmp_path / "proxy ws"
    ws.mkdir()
    (ws / "app.txt").write_text("status: bug\n", encoding="utf-8")

    edit_args = json.dumps({"path": "app.txt", "old": "status: bug", "new": "status: ok"})
    responses = [
        _completion(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "edit", "arguments": edit_args},
                    }
                ],
            }
        ),
        _completion({"role": "assistant", "content": "Changed."}),
    ]
    httpd, _state = _start_server(responses)
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        verify = (
            "grep -q 'status: ok' app.txt && "
            'test "$HTTP_PROXY" = "$HTTPS_PROXY" && '
            'test "$HTTP_PROXY" = "$http_proxy" && '
            'test "$HTTP_PROXY" = "$https_proxy" && '
            "printf '%s' \"$HTTP_PROXY\" | grep -Eq '^http://127\\.0\\.0\\.1:[0-9]+$'"
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "run",
                "Change the status in app.txt to ok",
                "--workspace",
                str(ws),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--allow-host",
                f"127.0.0.1:{httpd.server_address[1]}",
                "--verify",
                verify,
                "--quiet",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert (ws / "app.txt").read_text(encoding="utf-8") == "status: ok\n"


def test_cli_rejects_invalid_allow_host_before_starting_hxd(tmp_path: Path):
    binary = _binary()
    ws = tmp_path / "ws"
    ws.mkdir()
    env = os.environ.copy()
    env["HX_HXD"] = str(binary)
    env["PYTHONPATH"] = str(PYTHON_DIR)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hx",
            "run",
            "anything",
            "--workspace",
            str(ws),
            "--allow-host",
            "http://bad.example",
            "--quiet",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(PYTHON_DIR),
        timeout=60,
    )
    assert proc.returncode == 2
    assert "invalid allowlist host" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_cli_model_requests_git_push_through_broker_without_token_in_sandbox(tmp_path: Path):
    binary = _binary()
    git_env = _git_env(tmp_path)
    ws = tmp_path / "repo"
    ws.mkdir()
    _git(["init", "-b", "main"], ws, git_env)
    _git(
        [
            "-c",
            "user.name=CLI Test",
            "-c",
            "user.email=cli@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
        ws,
        git_env,
    )
    sha = _git(["rev-parse", "HEAD"], ws, git_env)
    remote = ws / "remotes" / "origin.git"
    remote.parent.mkdir()
    _git(["init", "--bare", str(remote)], ws, git_env)
    _git(["remote", "add", "origin", "remotes/origin.git"], ws, git_env)

    broker_args = json.dumps({"action": "git_push", "remote": "origin", "branch": "main"})
    responses = [
        _completion(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_broker",
                        "type": "function",
                        "function": {"name": "broker", "arguments": broker_args},
                    }
                ],
            }
        ),
        _completion({"role": "assistant", "content": "Pushed branch main."}),
    ]
    httpd, state = _start_server(responses)
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        env["HX_GIT_TOKEN"] = "unit-test-host-token-not-shared"
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        verify = (
            f'test "$(git --git-dir=remotes/origin.git rev-parse refs/heads/main)" = "{sha}" && '
            'test -z "$HX_GIT_TOKEN"'
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "run",
                "Push the current branch",
                "--workspace",
                str(ws),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--verify",
                verify,
                "--quiet",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "Pushed branch main." in proc.stdout
    assert _git(["--git-dir", str(remote), "rev-parse", "refs/heads/main"], ws, git_env) == sha
    assert len(state["requests"]) == 2
    telemetry = (ws / ".hx" / "telemetry.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in telemetry.splitlines()]
    broker_events = [e for e in events if e.get("event") == "tool" and e.get("tool") == "broker"]
    assert len(broker_events) == 1
    assert broker_events[0]["ok"] is True
    assert "unit-test-host-token-not-shared" not in telemetry
    assert "unit-test-host-token-not-shared" not in proc.stderr


def test_cli_parallel_runs_tasks_in_isolated_worktrees(tmp_path: Path):
    binary = _binary()
    git_env = _git_env(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-b", "main"], repo, git_env)
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    (repo / "b.txt").write_text("base\n", encoding="utf-8")
    _git(["add", "."], repo, git_env)
    _git(
        [
            "-c",
            "user.name=CLI Test",
            "-c",
            "user.email=cli@example.invalid",
            "commit",
            "-m",
            "initial",
        ],
        repo,
        git_env,
    )
    state: dict = {"requests": []}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            with lock:
                state["requests"].append(body)
            messages = body.get("messages", [])
            user = next((m.get("content", "") for m in messages if m.get("role") == "user"), "")
            has_tool = any(m.get("role") == "tool" for m in messages)
            if isinstance(user, str) and "a.txt" in user:
                path, old, new = "a.txt", "base", "one"
            elif isinstance(user, str) and "b.txt" in user:
                path, old, new = "b.txt", "base", "two"
            else:
                path = old = new = ""
            if not has_tool and path:
                tool_calls = [
                    {
                        "id": "call_edit",
                        "type": "function",
                        "function": {
                            "name": "edit",
                            "arguments": json.dumps({"path": path, "old": old, "new": new}),
                        },
                    }
                ]
                message = {"role": "assistant", "content": None, "tool_calls": tool_calls}
            else:
                message = {"role": "assistant", "content": f"done:{path}"}
            data = json.dumps(_completion(message)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "parallel",
                "Set a.txt to one",
                "Set b.txt to two",
                "--workspace",
                str(repo),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--workers",
                "2",
                "--model-concurrency",
                "2",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "done:a.txt" in proc.stdout
    assert "done:b.txt" in proc.stdout
    assert len(state["requests"]) == 4
    assert (repo / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert (repo / "b.txt").read_text(encoding="utf-8") == "base\n"
    worktrees = repo / ".hx" / "worktrees"
    assert not worktrees.exists() or not any(worktrees.iterdir())
    listed = _git(["worktree", "list", "--porcelain"], repo, git_env)
    assert listed.count("worktree ") == 1
    assert "sk-smoke" not in proc.stderr and "sk-smoke" not in proc.stdout


def test_cli_run_tui_streams_sse_and_prints_activity_summary(tmp_path: Path):
    binary = _binary()
    ws = tmp_path / "tui ws"
    ws.mkdir()
    (ws / "app.txt").write_text("status: bug\n", encoding="utf-8")

    edit_args = json.dumps({"path": "app.txt", "old": "status: bug", "new": "status: ok"})
    responses = [
        _completion(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "edit", "arguments": edit_args},
                    }
                ],
            }
        ),
        _completion({"role": "assistant", "content": "Changed app.txt status to ok."}),
    ]
    httpd, state = _start_server(responses)
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "run",
                "Change the status in app.txt to ok",
                "--workspace",
                str(ws),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--verify",
                "grep -q 'status: ok' app.txt",
                "--tui",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert len(state["requests"]) == 2
    for request in state["requests"]:
        body = request["body"]
        assert body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
    assert (ws / "app.txt").read_text(encoding="utf-8") == "status: ok\n"

    # The subprocess stdout is a pipe, so the TUI degrades to plain streaming.
    assert "\x1b[" not in proc.stdout
    assert "Changed app.txt status to ok." in proc.stdout
    assert proc.stdout.count("Changed app.txt status to ok.") == 1
    assert "[hx] backend=" in proc.stdout
    assert "1 tool call(s): edit" in proc.stdout
    assert "[hx] ok=True reason=done turns=2 tool_calls=1 in=100 out=20 " in proc.stdout
    assert "models=test-model:2 escalations=0" in proc.stdout
    assert "sk-smoke" not in proc.stdout and "sk-smoke" not in proc.stderr
    assert proc.stderr == ""


def _ab_server(*, fail_prompt: str | None = None):
    """Server where a task mentioning a.txt/b.txt edits it, then says done:path."""
    state: dict = {"requests": []}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            with lock:
                state["requests"].append(body)
            messages = body.get("messages", [])
            user = next((m.get("content", "") for m in messages if m.get("role") == "user"), "")
            if fail_prompt and isinstance(user, str) and fail_prompt in user:
                data = json.dumps({"error": {"message": "bad prompt"}}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            has_tool = any(m.get("role") == "tool" for m in messages)
            if isinstance(user, str) and "a.txt" in user:
                path, old, new = "a.txt", "base", "one"
            elif isinstance(user, str) and "b.txt" in user:
                path, old, new = "b.txt", "base", "two"
            else:
                path = old = new = ""
            if not has_tool and path:
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_edit",
                            "type": "function",
                            "function": {
                                "name": "edit",
                                "arguments": json.dumps({"path": path, "old": old, "new": new}),
                            },
                        }
                    ],
                }
            else:
                message = {"role": "assistant", "content": f"done:{path}"}
            data = json.dumps(_completion(message)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, state


def _edit_worktree_repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    git_env = _git_env(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-b", "main"], repo, git_env)
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    (repo / "b.txt").write_text("base\n", encoding="utf-8")
    _git(["add", "."], repo, git_env)
    _git(
        [
            "-c",
            "user.name=CLI Test",
            "-c",
            "user.email=cli@example.invalid",
            "commit",
            "-m",
            "initial",
        ],
        repo,
        git_env,
    )
    return repo, git_env


def test_cli_batch_runs_tasks_and_prints_json_results(tmp_path: Path):
    binary = _binary()
    repo, git_env = _edit_worktree_repo(tmp_path)
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(
        json.dumps(
            [
                {"id": "alpha", "prompt": "Set a.txt to one"},
                {"id": "beta", "prompt": "Set b.txt to two"},
            ]
        ),
        encoding="utf-8",
    )
    httpd, state = _ab_server()
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "batch",
                str(tasks_file),
                "--workspace",
                str(repo),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--workers",
                "2",
                "--model-concurrency",
                "2",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert proc.stderr == ""
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert [task["id"] for task in payload["tasks"]] == ["alpha", "beta"]
    assert [task["text"] for task in payload["tasks"]] == ["done:a.txt", "done:b.txt"]
    for task in payload["tasks"]:
        assert task["ok"] is True
        assert task["reason"] == "done"
        assert task["error"] is None
        result = task["result"]
        assert result["ok"] is True
        assert result["turns"] == 2
        assert result["tool_calls"] == 1
        assert result["input_tokens"] == 100
        assert result["output_tokens"] == 20
        assert result["model_turns"] == {"test-model": 2}
        assert result["escalations"] == 0
    assert payload["totals"] == {
        "tasks": 2,
        "succeeded": 2,
        "failed": 0,
        "tool_calls": 2,
        "input_tokens": 200,
        "output_tokens": 40,
        "cached_tokens": 0,
        "cached_share": 0.0,
        "cost_usd": 0.0,
        "model_turns": {"test-model": 4},
        "escalations": 0,
    }
    assert len(state["requests"]) == 4
    assert all("stream" not in body for body in state["requests"])
    assert (repo / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert (repo / "b.txt").read_text(encoding="utf-8") == "base\n"
    worktrees = repo / ".hx" / "worktrees"
    assert not worktrees.exists() or not any(worktrees.iterdir())
    listed = _git(["worktree", "list", "--porcelain"], repo, git_env)
    assert listed.count("worktree ") == 1
    assert "sk-smoke" not in proc.stderr and "sk-smoke" not in proc.stdout


def test_cli_batch_returns_1_when_a_task_fails(tmp_path: Path):
    binary = _binary()
    repo, _git_env_value = _edit_worktree_repo(tmp_path)
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(
        json.dumps(
            [
                {"id": "good", "prompt": "Set a.txt to one"},
                {"id": "bad", "prompt": "Please explode this task"},
            ]
        ),
        encoding="utf-8",
    )
    httpd, _state = _ab_server(fail_prompt="explode")
    try:
        env = os.environ.copy()
        env["HX_API_KEY"] = "sk-smoke"
        env["HX_HXD"] = str(binary)
        env["PYTHONPATH"] = str(PYTHON_DIR)
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hx",
                "batch",
                str(tasks_file),
                "--workspace",
                str(repo),
                "--base-url",
                base_url,
                "--model",
                "test-model",
                "--workers",
                "2",
                "--model-concurrency",
                "2",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PYTHON_DIR),
            timeout=120,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert proc.returncode == 1, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    good, bad = payload["tasks"]
    assert good["id"] == "good" and good["ok"] is True and good["text"] == "done:a.txt"
    assert bad["id"] == "bad" and bad["ok"] is False
    assert bad["reason"].startswith("gateway error:")
    assert "HTTP 400" in bad["reason"]
    assert bad["error"] is None
    assert bad["result"]["ok"] is False
    assert bad["result"]["input_tokens"] == 0
    assert payload["totals"]["tasks"] == 2
    assert payload["totals"]["succeeded"] == 1
    assert payload["totals"]["failed"] == 1
    assert payload["totals"]["input_tokens"] == 100
    assert payload["totals"]["model_turns"] == {"test-model": 2}
    assert "hx: task bad failed (gateway error:" in proc.stderr
    assert "HTTP 400" in proc.stderr
    worktrees = repo / ".hx" / "worktrees"
    assert not worktrees.exists() or not any(worktrees.iterdir())


def test_cli_batch_rejects_invalid_tasks_file(tmp_path: Path):
    binary = _binary()
    ws = tmp_path / "ws"
    ws.mkdir()
    bad = tmp_path / "bad.json"
    bad.write_text('{"prompt": "not an array"}', encoding="utf-8")
    env = os.environ.copy()
    env["HX_HXD"] = str(binary)
    env["PYTHONPATH"] = str(PYTHON_DIR)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hx",
            "batch",
            str(bad),
            "--workspace",
            str(ws),
            "--quiet",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(PYTHON_DIR),
        timeout=60,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "must contain a non-empty JSON array" in proc.stderr
    assert "Traceback" not in proc.stderr

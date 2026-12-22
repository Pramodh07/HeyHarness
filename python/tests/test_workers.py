"""Parallel worker tests: worktree isolation, no cross-talk, shared limits."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from hx.hxd import resolve_binary
from hx.types import Reply, ToolCall, Usage
from hx.workers import ParallelWorkers, WorkerConfig, WorkerJob


def _binary() -> Path:
    try:
        return resolve_binary()
    except FileNotFoundError as exc:
        pytest.skip(str(exc))


def _git_available() -> str:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git executable required")
    return git


def _git_env() -> dict[str, str]:
    return {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
    }


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        [_git_available(), *args],
        cwd=repo,
        env=_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    (repo / "b.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


class RoutingGateway:
    """Replies per worker prompt with an edit, then a final answer.

    The edit target and replacement are derived from the task prompt and
    conversation, so interleaved calls from different workers stay independent.
    """

    def __init__(self, *, delay: float = 0.0) -> None:
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self.calls = 0
        self.requests: list[list[dict[str, Any]]] = []

    async def call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
    ) -> Reply:
        del tools, max_tokens
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.requests.append([dict(message) for message in messages])
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            user = next((m["content"] for m in messages if m.get("role") == "user"), "")
            tool_results = [m for m in messages if m.get("role") == "tool"]
            model_name = model or "default"
            if isinstance(user, str) and user.startswith("edit:"):
                _, path, old, new = user.split(":")
                if not tool_results:
                    args = json.dumps({"path": path, "old": old, "new": new})
                    call = ToolCall(id=f"call_{self.calls}", name="edit", raw_arguments=args)
                    return Reply(
                        text="",
                        tool_calls=[call],
                        usage=Usage(input_tokens=100, output_tokens=10, cached_tokens=20),
                        model=model_name,
                    )
                return Reply(
                    text=f"edited {path}",
                    tool_calls=[],
                    usage=Usage(input_tokens=100, output_tokens=10, cached_tokens=20),
                    model=model_name,
                )
            if isinstance(user, str) and user == "fail":
                raise RuntimeError("scripted failure")
            return Reply(
                text=f"done: {user}",
                tool_calls=[],
                usage=Usage(input_tokens=10, output_tokens=5),
                model=model_name,
            )
        finally:
            self.active -= 1

    async def aclose(self) -> None:
        return None


def _config(repo: Path, tmp_path: Path, **kwargs: Any) -> WorkerConfig:
    defaults: dict[str, Any] = {
        "binary": _binary(),
        "repo": repo,
        "backend": "identity",
        "model": "fake-cheap",
        "max_turns": 2,
        "keep_worktrees": False,
    }
    defaults.update(kwargs)
    return WorkerConfig(**defaults)


def _worktree_dirs(repo: Path) -> list[Path]:
    base = repo / ".hx" / "worktrees"
    return sorted(base.iterdir()) if base.is_dir() else []


def test_parallel_workers_isolate_worktrees_and_results(tmp_path):
    repo = _make_repo(tmp_path)
    gateway = RoutingGateway(delay=0.05)
    workers = ParallelWorkers(_config(repo, tmp_path, max_workers=2, model_concurrency=2))
    jobs = [
        WorkerJob(id="task-1", prompt="edit:a.txt:base:one"),
        WorkerJob(id="task-2", prompt="edit:b.txt:base:two"),
    ]
    outcomes = asyncio.run(workers.run(jobs, gateway))

    assert [outcome.id for outcome in outcomes] == ["task-1", "task-2"]
    assert all(outcome.ok and outcome.reason == "done" for outcome in outcomes)
    assert [outcome.text for outcome in outcomes] == ["edited a.txt", "edited b.txt"]
    assert gateway.max_active == 2, "workers did not overlap on the shared gateway"
    # No request from one worker contains the other worker's prompt.
    for request in gateway.requests:
        text = json.dumps(request)
        assert not ("task-1" in text and "task-2" in text)
        if "edit:a.txt" in text:
            assert "edit:b.txt" not in text
        else:
            assert "edit:b.txt" in text and "edit:a.txt" not in text
    # Each worker's edit landed only in its own worktree; main stays untouched.
    assert (repo / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert (repo / "b.txt").read_text(encoding="utf-8") == "base\n"
    assert _worktree_dirs(repo) == []
    listed = _git(repo, "worktree", "list", "--porcelain")
    assert listed.count("worktree ") == 1
    # Telemetry was written inside each isolated worktree and removed with it.
    assert (repo / ".hx").is_dir()
    assert workers.manager.owned == frozenset()


def test_parallel_workers_keep_worktrees_and_telemetry_when_requested(tmp_path):
    repo = _make_repo(tmp_path)
    gateway = RoutingGateway()
    workers = ParallelWorkers(_config(repo, tmp_path, keep_worktrees=True, max_workers=2))
    outcomes = asyncio.run(
        workers.run(
            [
                WorkerJob(id="w1", prompt="edit:a.txt:base:one"),
                WorkerJob(id="w2", prompt="edit:b.txt:base:two"),
            ],
            gateway,
        )
    )
    assert all(outcome.ok for outcome in outcomes)
    w1 = repo / ".hx" / "worktrees" / "w1"
    w2 = repo / ".hx" / "worktrees" / "w2"
    assert (w1 / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert (w2 / "b.txt").read_text(encoding="utf-8") == "two\n"
    assert (w1 / ".hx" / "telemetry.jsonl").is_file()
    assert (w2 / ".hx" / "telemetry.jsonl").is_file()
    # The manager still owns them and can clean up explicitly.
    assert workers.manager.owned == frozenset({"w1", "w2"})
    asyncio.run(workers.manager.cleanup())
    assert not w1.exists() and not w2.exists()


def test_global_model_semaphore_applies_across_workers(tmp_path):
    repo = _make_repo(tmp_path)
    gateway = RoutingGateway(delay=0.03)
    workers = ParallelWorkers(_config(repo, tmp_path, max_workers=4, model_concurrency=1))
    jobs = [
        WorkerJob(id="j1", prompt="one"),
        WorkerJob(id="j2", prompt="two"),
        WorkerJob(id="j3", prompt="three"),
    ]
    outcomes = asyncio.run(workers.run(jobs, gateway))
    assert [outcome.id for outcome in outcomes] == ["j1", "j2", "j3"]
    assert all(outcome.ok for outcome in outcomes)
    assert gateway.max_active == 1
    assert gateway.calls == 3
    assert _worktree_dirs(repo) == []


def test_worker_limit_caps_concurrent_sessions_and_failures_are_isolated(tmp_path):
    repo = _make_repo(tmp_path)
    gateway = RoutingGateway(delay=0.03)
    workers = ParallelWorkers(_config(repo, tmp_path, max_workers=2, model_concurrency=3))
    jobs = [
        WorkerJob(id="ok1", prompt="alpha"),
        WorkerJob(id="bad", prompt="fail"),
        WorkerJob(id="ok2", prompt="beta"),
    ]
    outcomes = asyncio.run(workers.run(jobs, gateway))
    assert [outcome.id for outcome in outcomes] == ["ok1", "bad", "ok2"]
    assert outcomes[0].ok and outcomes[2].ok
    assert outcomes[1].ok is False
    assert outcomes[1].reason == "error"
    assert outcomes[1].error and "RuntimeError: scripted failure" in outcomes[1].error
    assert gateway.max_active <= 2
    assert _worktree_dirs(repo) == []
    assert (repo / "a.txt").read_text(encoding="utf-8") == "base\n"


def test_worker_strong_price_falls_back_to_primary_only_when_unset(tmp_path):
    repo = _make_repo(tmp_path)
    fallback = ParallelWorkers(
        _config(
            repo,
            tmp_path,
            model="cheap",
            strong_model="strong",
            price_in=1.0,
            price_out=2.0,
            strong_price_in=None,
            strong_price_out=None,
        )
    )
    assert fallback._model_prices() == {"strong": (1.0, 2.0)}

    explicit_zero = ParallelWorkers(
        _config(
            repo,
            tmp_path,
            model="cheap",
            strong_model="strong",
            price_in=1.0,
            price_out=2.0,
            strong_price_in=0.0,
            strong_price_out=0.0,
        )
    )
    assert explicit_zero._model_prices() == {"strong": (0.0, 0.0)}


def test_duplicate_job_ids_are_rejected(tmp_path):
    repo = _make_repo(tmp_path)
    workers = ParallelWorkers(_config(repo, tmp_path))
    jobs = [WorkerJob(id="dup", prompt="a"), WorkerJob(id="dup", prompt="b")]
    with pytest.raises(ValueError, match="unique"):
        asyncio.run(workers.run(jobs, RoutingGateway()))
    assert _worktree_dirs(repo) == []


def test_bad_job_id_is_reported_without_aborting_others(tmp_path):
    repo = _make_repo(tmp_path)
    workers = ParallelWorkers(_config(repo, tmp_path, max_workers=2))
    jobs = [WorkerJob(id="good", prompt="hello"), WorkerJob(id="../escape", prompt="nope")]
    outcomes = asyncio.run(workers.run(jobs, RoutingGateway()))
    assert [outcome.id for outcome in outcomes] == ["good", "../escape"]
    assert outcomes[0].ok is True
    assert outcomes[1].ok is False and outcomes[1].reason == "error"
    assert _worktree_dirs(repo) == []
    assert not (tmp_path / "escape").exists()

"""Worktree manager tests against a real temporary git repository."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from hx.worktrees import WorktreeError, WorktreeManager


def _git_binary() -> str:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git executable required")
    return git


def _run(coro):
    return asyncio.run(coro)


def _env() -> dict[str, str]:
    return {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
    }


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_git_binary(), *args],
        cwd=repo,
        env=_env(),
        capture_output=True,
        text=True,
        check=check,
    )


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_worktrees_isolate_edits_and_clean_up(tmp_path):
    repo = _repo(tmp_path)
    manager = WorktreeManager(repo)

    async def scenario():
        w1 = await manager.create("w1")
        w2 = await manager.create("w2")
        (w1 / "a.txt").write_text("one\n", encoding="utf-8")
        (w2 / "a.txt").write_text("two\n", encoding="utf-8")
        assert manager.owned == frozenset({"w1", "w2"})
        assert (w1 / "a.txt").read_text(encoding="utf-8") == "one\n"
        assert (w2 / "a.txt").read_text(encoding="utf-8") == "two\n"
        assert (repo / "a.txt").read_text(encoding="utf-8") == "base\n"
        # A junction inside a worktree must never make cleanup delete outside data.
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep\n", encoding="utf-8")
        if sys.platform == "win32":
            link = w1 / "link"
            made = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert made.returncode == 0, made.stderr or made.stdout
        await manager.cleanup()
        assert not w1.exists() and not w2.exists()
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep\n"
        listed = _git(repo, "worktree", "list", "--porcelain").stdout
        assert listed.count("worktree ") == 1

    _run(scenario())


def test_worktree_rejects_bad_names_refs_and_unowned_removal(tmp_path):
    repo = _repo(tmp_path)
    with pytest.raises(WorktreeError):
        WorktreeManager(repo, base_ref="../evil")
    with pytest.raises(WorktreeError):
        WorktreeManager(tmp_path / "missing")
    manager = WorktreeManager(repo)
    for name in ("../escape", "..", ".", "a/b", "", "x" * 65):
        with pytest.raises(WorktreeError):
            manager.path_for(name)

    async def scenario():
        existing = manager.worktrees_dir / "w1"
        existing.mkdir(parents=True)
        (existing / "marker.txt").write_text("keep", encoding="utf-8")
        with pytest.raises(WorktreeError, match="already exists"):
            await manager.create("w1")
        (existing / "marker.txt").unlink()
        existing.rmdir()
        await manager.create("w1")
        with pytest.raises(WorktreeError, match="already exists"):
            await manager.create("w1")
        await manager.cleanup()

        unowned = manager.worktrees_dir / "unowned"
        unowned.mkdir(parents=True)
        (unowned / "keep.txt").write_text("keep", encoding="utf-8")
        with pytest.raises(WorktreeError, match="not owned"):
            await manager.remove("unowned")
        assert (unowned / "keep.txt").read_text(encoding="utf-8") == "keep"

    _run(scenario())


def test_worktree_creation_ignores_malicious_hooks_filters_and_host_env(tmp_path):
    repo = _repo(tmp_path)
    marker = tmp_path / "pwned"
    (repo / ".gitattributes").write_text("*.txt filter=evil\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-m", "attributes")
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "changed")
    # A command filter and a checkout hook that would both write a marker file.
    command = f'cmd /c echo PWNED > "{marker}"'
    _git(repo, "config", "filter.evil.smudge", command)
    _git(repo, "config", "filter.evil.clean", command)
    _git(repo, "config", "filter.evil.process", command)
    _git(repo, "config", "filter.evil.required", "true")
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\necho PWNED > '{marker}'\n", encoding="utf-8")

    async def scenario():
        manager = WorktreeManager(repo)
        wt = await manager.create("w1")
        assert (wt / "a.txt").read_text(encoding="utf-8") == "changed\n"
        assert not marker.exists()
        await manager.cleanup()

    _run(scenario())


def test_host_git_env_allowlist_excludes_secrets(monkeypatch):
    from hx.worktrees import _host_env

    monkeypatch.setenv("HX_HOST_SECRET", "leak")
    monkeypatch.setenv("HX_API_KEY", "sk-leak")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "C:/evil/config")
    env = _host_env()
    assert "HX_HOST_SECRET" not in env
    assert "HX_API_KEY" not in env
    assert "GIT_CONFIG_GLOBAL" not in env
    assert "PATH" in env


def test_worktree_reports_non_git_directory_as_error(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    manager = WorktreeManager(plain)

    async def scenario():
        with pytest.raises(WorktreeError):
            await manager.create("w1")
        assert manager.owned == frozenset()

    _run(scenario())

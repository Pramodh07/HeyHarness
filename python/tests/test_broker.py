"""Host credential-broker tests using real local git repositories.

The broker must perform a host-side push that the sandbox could not do
directly, never execute hooks/config from the workspace or target repo, and
never expose a host token in argv, the workspace, or returned output.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from hx.broker import Broker, BrokerError, PushResult, parse_git_hosts

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None, reason="git executable required for broker tests")


def _git_env(tmp_path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in (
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
    ):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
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
    assert GIT is not None
    result = subprocess.run(
        [GIT, *args],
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


def _repo_with_remote(tmp_path: Path) -> tuple[Path, Path, str, dict[str, str]]:
    env = _git_env(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _git(["init", "-b", "main"], workspace, env)
    _git(
        [
            "-c",
            "user.name=Broker Test",
            "-c",
            "user.email=broker@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
        workspace,
        env,
    )
    sha = _git(["rev-parse", "HEAD"], workspace, env)
    remote = workspace / "remotes" / "origin.git"
    remote.parent.mkdir()
    _git(["init", "--bare", str(remote)], workspace, env)
    _git(["remote", "add", "origin", "remotes/origin.git"], workspace, env)
    return workspace, remote, sha, env


def _set_remote(workspace: Path, url: str, env: dict[str, str]) -> None:
    _git(["config", "remote.origin.url", url], workspace, env)


def test_local_push_succeeds_without_any_token(tmp_path, monkeypatch):
    monkeypatch.delenv("HX_GIT_TOKEN", raising=False)
    workspace, remote, sha, env = _repo_with_remote(tmp_path)

    broker = Broker(workspace)
    result = asyncio.run(broker.git_push())

    assert isinstance(result, PushResult)
    assert (result.exit_code, result.remote, result.branch) == (0, "origin", "main")
    assert _git(["--git-dir", str(remote), "rev-parse", "refs/heads/main"], workspace, env) == sha


def test_local_push_does_not_run_hooks_in_the_target_repository(tmp_path, monkeypatch):
    monkeypatch.delenv("HX_GIT_TOKEN", raising=False)
    workspace, remote, _sha, env = _repo_with_remote(tmp_path)
    marker = workspace / "hook-ran.txt"
    evil_hooks = workspace / "evil-hooks"
    evil_hooks.mkdir()
    hook = evil_hooks / "pre-receive"
    hook_posix = marker.as_posix()
    hook.write_text(
        f"#!/bin/sh\necho pwned > '{hook_posix}'\npwd > \"{hook_posix}.pwd\"\n",
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)
    # Even a target repo that points core.hooksPath at an attacker directory
    # must not get a host-side hook execution.
    _git(
        ["config", "--file", str(remote / "config"), "core.hooksPath", str(evil_hooks)],
        workspace,
        env,
    )

    result = asyncio.run(Broker(workspace).git_push())

    assert result.exit_code == 0, result.output
    assert not marker.exists(), "target-repo hook executed during broker push"
    assert not Path(f"{marker}.pwd").exists()


def test_https_push_passes_token_only_in_host_git_env_and_redacts_output(tmp_path, monkeypatch):
    workspace, _remote, _sha, env = _repo_with_remote(tmp_path)
    _set_remote(workspace, "https://github.com/org/repo.git", env)
    token = "unit-test-dummy-token-0123456789"
    monkeypatch.setenv("HX_GIT_TOKEN", token)

    broker = Broker(workspace, allowed_git_hosts=frozenset({"github.com"}))
    calls: list[tuple[list[str], dict[str, str]]] = []

    async def fake_git(args: list[str], git_env: dict[str, str], cwd: str) -> tuple[int, str, str]:
        del cwd
        calls.append((list(args), dict(git_env)))
        if "config" in args:
            return 0, "https://github.com/org/repo.git\0", ""
        return 1, f"remote rejected credential {token}", ""

    monkeypatch.setattr(broker, "_run_git_process", fake_git)
    result = asyncio.run(broker.git_push())

    assert result.exit_code == 1
    assert token not in result.output
    assert "[redacted]" in result.output
    assert len(calls) == 2
    config_args, config_env = calls[0]
    push_args, push_env = calls[1]
    assert "--null" in config_args
    assert "--no-includes" in config_args
    assert "HX_GIT_TOKEN" not in config_env
    assert all(token not in arg for arg in push_args)
    assert "HX_GIT_TOKEN" not in push_env
    token_keys = [
        key
        for key, value in push_env.items()
        if key.startswith("GIT_CONFIG_VALUE_") and value == f"Authorization: Bearer {token}"
    ]
    assert len(token_keys) == 1
    assert all(token not in value for key, value in push_env.items() if key != token_keys[0])
    settings = {
        push_env[f"GIT_CONFIG_KEY_{index}"]: push_env[f"GIT_CONFIG_VALUE_{index}"]
        for index in range(int(push_env["GIT_CONFIG_COUNT"]))
    }
    assert "core.hooksPath" in settings
    assert settings["credential.helper"] == ""
    assert settings["gc.auto"] == "0"


def test_broker_denies_unallowlisted_or_credentialed_remote_urls(tmp_path, monkeypatch):
    monkeypatch.delenv("HX_GIT_TOKEN", raising=False)
    workspace, _remote, _sha, env = _repo_with_remote(tmp_path)
    broker = Broker(workspace, allowed_git_hosts=frozenset({"github.com"}))

    cases: list[tuple[str, str]] = [
        ("https://evil.example/org/repo.git", "not in the broker allowlist"),
        ("https://github.com/org/repo.git", "no host git token configured"),
        ("https://user:secret@github.com/org/repo.git", "must not embed credentials"),
        ("http://github.com/org/repo.git", "plain http git remotes are not allowed"),
        ("ssh://git@github.com/org/repo.git", "not allowed"),
        ("git@github.com:org/repo.git", "local git remote does not exist"),
        ("\\\\server\\share\\repo.git", "UNC / network-share"),
    ]
    for url, message in cases:
        _set_remote(workspace, url, env)
        with pytest.raises(BrokerError, match=message):
            asyncio.run(broker.git_push())

    outside = tmp_path / "outside.git"
    _git(["init", "--bare", str(outside)], tmp_path, env)
    _set_remote(workspace, str(outside), env)
    with pytest.raises(BrokerError, match="local git remote must be inside the workspace"):
        asyncio.run(broker.git_push())


def test_broker_validates_remote_and_branch_inputs(tmp_path, monkeypatch):
    monkeypatch.delenv("HX_GIT_TOKEN", raising=False)
    workspace, _remote, _sha, _env = _repo_with_remote(tmp_path)
    broker = Broker(workspace)

    with pytest.raises(BrokerError, match="invalid git remote name"):
        asyncio.run(broker.git_push(remote="../origin"))
    with pytest.raises(BrokerError, match="invalid branch name"):
        asyncio.run(broker.git_push(branch="--upload-pack=evil"))
    with pytest.raises(BrokerError, match="invalid branch name"):
        asyncio.run(broker.git_push(branch="main..other"))
    with pytest.raises(BrokerError, match="has no commit to push"):
        asyncio.run(broker.git_push(branch="missing"))

    assert parse_git_hosts(" GitHub.com, gitlab.example ,, ") == frozenset(
        {"github.com", "gitlab.example"}
    )

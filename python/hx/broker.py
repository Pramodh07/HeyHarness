"""Host-side credential broker for privileged actions.

The model never holds a token. It asks for an action (currently `git_push`);
the host checks policy and performs the action with a host-held credential.
For `git_push` the host runs git against a sanitized, host-owned temporary git
directory that borrows the workspace object database read-only, so repo config
and hooks written inside the sandbox are never executed or trusted.

Tokens are read from the host environment at call time, passed only to the
host git subprocess's environment (never argv), and redacted from output.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlsplit

from .cap import cap_text

_SAFE_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")

_HOST_ENV_KEYS = (
    "PATH",
    "SystemRoot",
    "windir",
    "PATHEXT",
    "ComSpec",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "ProgramData",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PROCESSOR_ARCHITECTURE",
)


class BrokerError(RuntimeError):
    """A privileged action was refused or failed; the message is safe to show."""


@dataclass(slots=True)
class PushResult:
    remote: str
    branch: str
    exit_code: int
    output: str


class BrokerHost(Protocol):
    async def git_push(self, remote: str = "origin", branch: str | None = None) -> PushResult: ...


@dataclass(slots=True)
class _RemoteTarget:
    kind: str  # "https" or "local"
    value: str
    host: str = ""


def parse_git_hosts(raw: str) -> frozenset[str]:
    """Parse a comma-separated host allowlist for broker HTTPS pushes."""
    hosts: set[str] = set()
    for item in raw.split(","):
        host = item.strip().lower()
        if host:
            hosts.add(host)
    return frozenset(hosts)


def _host_git_env() -> dict[str, str]:
    """A minimal host environment for git: no API keys or other host secrets."""
    env: dict[str, str] = {}
    for key in _HOST_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    return env


def _valid_branch(branch: str) -> bool:
    if not branch or not _SAFE_BRANCH_RE.fullmatch(branch):
        return False
    if branch.startswith(("-", "/")) or branch.endswith(("/", ".")):
        return False
    if ".." in branch or "//" in branch or "@{" in branch:
        return False
    return not any(
        not part or part.startswith(".") or part.endswith(".lock") or part.endswith(".")
        for part in branch.split("/")
    )


class Broker:
    """Executes host-side privileged actions under a small, auditable policy."""

    def __init__(
        self,
        workspace: Path,
        *,
        allowed_git_hosts: frozenset[str] = frozenset(),
        git_binary: str = "git",
        timeout_s: float = 120.0,
        token_env: str = "HX_GIT_TOKEN",
        max_output_chars: int = 4_000,
    ) -> None:
        self.workspace = workspace.resolve()
        self.allowed_git_hosts = frozenset(host.lower() for host in allowed_git_hosts if host)
        self.git_binary = git_binary
        self.timeout_s = timeout_s
        self.token_env = token_env
        self.max_output_chars = max_output_chars

    def _inside(self, root: Path, path: Path, message: str) -> Path:
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            raise BrokerError(message) from None
        if not resolved.is_relative_to(root):
            raise BrokerError(f"{message} (outside allowed directory)")
        return resolved

    @staticmethod
    def _read_text(path: Path, message: str) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raise BrokerError(message) from None

    def _classify_remote(self, url: str) -> _RemoteTarget:
        if not url or any(ord(c) < 0x20 or c in " \t" for c in url):
            raise BrokerError("git remote URL is empty or contains whitespace/control characters")
        if url.startswith(("\\\\", "//")):
            raise BrokerError("UNC / network-share git remotes are not allowed")
        # Windows drive paths (`C:\repo`, `C:/repo`) parse as a URL scheme.
        if re.match(r"^[A-Za-z]:[\\/]", url):
            return self._local_target(url)
        try:
            parsed = urlsplit(url)
            scheme = parsed.scheme.lower()
        except ValueError:
            raise BrokerError("invalid git remote URL") from None
        if scheme == "https":
            if parsed.username is not None or parsed.password is not None:
                raise BrokerError("git remote URL must not embed credentials")
            try:
                host = (parsed.hostname or "").lower()
                port = parsed.port
            except ValueError:
                raise BrokerError("invalid https git remote URL") from None
            if not host:
                raise BrokerError("git remote URL has no host")
            if port not in (None, 443):
                raise BrokerError("https git remote must use port 443")
            if parsed.query or parsed.fragment:
                raise BrokerError("git remote URL must not have a query or fragment")
            if host not in self.allowed_git_hosts:
                raise BrokerError(
                    f"git host '{host}' is not in the broker allowlist (set HX_BROKER_GIT_HOSTS)"
                )
            return _RemoteTarget(kind="https", value=url, host=host)
        if scheme == "http":
            raise BrokerError("plain http git remotes are not allowed; use https")
        if scheme == "file":
            if parsed.netloc not in ("", "localhost"):
                raise BrokerError("file git remote must be local")
            raw_path = unquote(parsed.path)
            if re.match(r"^/[A-Za-z]:", raw_path):
                raw_path = raw_path[1:]
            return self._local_target(raw_path)
        if scheme in ("ssh", "git", "ext"):
            raise BrokerError(
                f"git remote scheme '{scheme}' is not allowed; use https or a local remote "
                "inside the workspace"
            )
        if scheme == "":
            return self._local_target(url)
        raise BrokerError(f"unsupported git remote URL scheme: {scheme}")

    def _local_target(self, raw: str) -> _RemoteTarget:
        path = Path(raw)
        if not path.is_absolute():
            path = self.workspace / path
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            raise BrokerError(f"local git remote does not exist: {raw}") from None
        if not resolved.is_relative_to(self.workspace):
            raise BrokerError("local git remote must be inside the workspace")
        if not resolved.is_dir():
            raise BrokerError("local git remote is not a directory")
        return _RemoteTarget(kind="local", value=str(resolved))

    def _resolve_branch(self, gitdir: Path, branch: str) -> str:
        ref_rel = f"refs/heads/{branch}"
        loose = gitdir / "refs" / "heads" / branch
        if loose.exists():
            resolved = self._inside(gitdir, loose, "branch ref is missing or unreadable")
            text = self._read_text(resolved, "branch ref is unreadable").strip()
            if _SHA_RE.fullmatch(text):
                return text
            raise BrokerError("branch ref is not a commit hash (symbolic refs are not supported)")
        packed = gitdir / "packed-refs"
        if packed.exists():
            resolved = self._inside(gitdir, packed, "packed-refs is unreadable")
            for line in self._read_text(resolved, "packed-refs is unreadable").splitlines():
                line = line.strip()
                if not line or line.startswith(("#", "^")):
                    continue
                sha, _, ref = line.partition(" ")
                if ref.strip() == ref_rel and _SHA_RE.fullmatch(sha):
                    return sha
        raise BrokerError(f"branch '{branch}' has no commit to push")

    async def _run_git_process(
        self, args: list[str], env: dict[str, str], cwd: str
    ) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise BrokerError(f"cannot start git: {exc}") from None
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), self.timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise BrokerError(f"git timed out after {self.timeout_s:.0f}s") from None
        return (
            proc.returncode if proc.returncode is not None else 1,
            stdout_b.decode("utf-8", "replace"),
            stderr_b.decode("utf-8", "replace"),
        )

    async def git_push(self, remote: str = "origin", branch: str | None = None) -> PushResult:
        """Push a local branch with host-held credentials; return redacted output."""
        if not _SAFE_REMOTE_RE.fullmatch(remote):
            raise BrokerError("invalid git remote name")
        if branch is not None and not _valid_branch(branch):
            raise BrokerError("invalid branch name")
        if not self.workspace.is_dir():
            raise BrokerError("workspace does not exist")

        gitdir_path = self.workspace / ".git"
        if not gitdir_path.is_dir():
            raise BrokerError("workspace is not a git repository (no .git directory)")
        gitdir = self._inside(self.workspace, gitdir_path, "workspace .git is unreadable")
        if not gitdir.is_dir():
            raise BrokerError("workspace .git is not a directory")
        objects = self._inside(self.workspace, gitdir / "objects", "git object store is missing")
        if not objects.is_dir():
            raise BrokerError("git object store is missing")
        config_path = self._inside(gitdir, gitdir / "config", "git config is missing")
        if not config_path.is_file():
            raise BrokerError("git config is missing")

        if branch is None:
            head_path = self._inside(gitdir, gitdir / "HEAD", "git HEAD is missing")
            head = self._read_text(head_path, "git HEAD is unreadable").strip()
            if not head.startswith("ref: refs/heads/"):
                raise BrokerError("HEAD is detached; pass an explicit branch")
            branch = head[len("ref: refs/heads/") :]
            if not _valid_branch(branch):
                raise BrokerError("current branch name is not supported by the broker")
        sha = self._resolve_branch(gitdir, branch)

        with tempfile.TemporaryDirectory(prefix="hx-broker-") as tmp_s:
            tmp = Path(tmp_s)
            empty_gitconfig = tmp / "gitconfig"
            empty_gitconfig.write_text("", encoding="utf-8")
            empty_hooks = tmp / "hooks"
            empty_hooks.mkdir()
            base_env = _host_git_env()
            base_env.update(
                {
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": str(empty_gitconfig),
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_PAGER": "cat",
                    "GIT_OPTIONAL_LOCKS": "0",
                }
            )

            config_cmd = [
                self.git_binary,
                "config",
                "--file",
                str(config_path),
                "--no-includes",
                "--null",
                "--get-all",
                f"remote.{remote}.url",
            ]
            code, out, _err = await self._run_git_process(config_cmd, base_env, str(tmp))
            urls = [part for part in out.split("\0") if part]
            if code != 0 or not urls:
                raise BrokerError(f"git remote '{remote}' not found in .git/config")
            if len(urls) != 1:
                raise BrokerError(f"git remote '{remote}' has multiple URLs; expected one")
            target = self._classify_remote(urls[0])

            token = ""
            if target.kind == "https":
                token = os.environ.get(self.token_env, "")
                if not token:
                    raise BrokerError(
                        "no host git token configured for https push (set HX_GIT_TOKEN)"
                    )
                if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in token):
                    raise BrokerError("host git token contains invalid characters")

            # Sanitized host-owned git dir: borrows objects read-only from the
            # workspace, has its own config, and no hooks.
            alternate = objects.as_posix()
            if any(c in alternate for c in ("\n", "\r", "\0")):
                raise BrokerError("workspace path cannot be used as a git alternate")
            temp_git = tmp / "git"
            (temp_git / "objects" / "info").mkdir(parents=True)
            (temp_git / "refs" / "heads").mkdir(parents=True)
            (temp_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (temp_git / "config").write_text(
                "[core]\n\trepositoryformatversion = 0\n\tbare = true\n", encoding="utf-8"
            )
            (temp_git / "objects" / "info" / "alternates").write_text(
                alternate + "\n", encoding="utf-8", newline="\n"
            )

            env = dict(base_env)
            settings = [
                ("core.hooksPath", str(empty_hooks)),
                ("core.fsmonitor", "false"),
                ("credential.helper", ""),
                ("gc.auto", "0"),
                ("receive.autogc", "false"),
                ("http.sslVerify", "true"),
                ("protocol.ext.allow", "never"),
            ]
            if token:
                # Passed via environment config (never argv); git applies it to
                # the host subprocess only.
                settings.append(("http.extraHeader", f"Authorization: Bearer {token}"))
            env["GIT_CONFIG_COUNT"] = str(len(settings))
            for index, (key, value) in enumerate(settings):
                env[f"GIT_CONFIG_KEY_{index}"] = key
                env[f"GIT_CONFIG_VALUE_{index}"] = value

            push_cmd = [
                self.git_binary,
                "--git-dir",
                str(temp_git),
                "push",
                "--porcelain",
            ]
            if target.kind == "local":
                # Git's local transport unsets GIT_CONFIG_* before exec'ing
                # receive-pack, so target-repo hooksPath/config would otherwise
                # apply. Pass explicit -c settings to receive-pack via a host
                # env var (the path may contain spaces; quoted expansion only).
                env["HX_BROKER_EMPTY_HOOKS"] = str(empty_hooks)
                push_cmd.append(
                    '--receive-pack=git -c core.hooksPath="$HX_BROKER_EMPTY_HOOKS" '
                    "-c core.fsmonitor=false -c gc.auto=0 -c maintenance.auto=0 "
                    "-c receive.autogc=false receive-pack"
                )
            push_cmd.extend([target.value, f"{sha}:refs/heads/{branch}"])
            code, out, err = await self._run_git_process(push_cmd, env, str(tmp))
            combined = "\n".join(part.strip() for part in (out, err) if part.strip())
            if token:
                combined = combined.replace(token, "[redacted]")
            output, _ = cap_text(combined, self.max_output_chars)
            return PushResult(remote=remote, branch=branch, exit_code=code, output=output)

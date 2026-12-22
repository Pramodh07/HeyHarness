"""Per-worker git worktree manager for parallel tasks.

Each worker gets a detached worktree checked out from the repository's base
ref, so concurrent edits never share a working tree. Worktree paths are
validated names under a dedicated directory and are removed without following
symlinks or junctions.

The repository `.git/config` can be influenced by untrusted task content, so
host git commands run with a reduced environment, disabled hooks, fsmonitor,
credential helpers and filters discovered from the repository config.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import stat
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_MAX_FILTER_KEYS = 256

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


class WorktreeError(RuntimeError):
    """A worktree operation failed; the message is safe to show."""


def _host_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _HOST_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    return env


def _valid_ref(ref: str) -> bool:
    if not _REF_RE.fullmatch(ref):
        return False
    if ref.startswith(("-", "/")) or ref.endswith(("/", ".")):
        return False
    if ".." in ref or "//" in ref or "@{" in ref:
        return False
    return not any(not part or part.startswith(".") for part in ref.split("/"))


def _filter_overrides(keys: list[str]) -> list[tuple[str, str]]:
    overrides: list[tuple[str, str]] = []
    drivers: set[str] = set()
    for key in keys:
        if "\x00" in key or "\n" in key or "\r" in key or not key.startswith("filter."):
            continue
        rest = key[len("filter.") :]
        if "." not in rest:
            continue
        driver, _attr = rest.rsplit(".", 1)
        if not driver:
            continue
        drivers.add(driver)
        overrides.append((key, "false" if key.endswith(".required") else ""))
    for driver in sorted(drivers):
        for attr in ("smudge", "clean", "process"):
            overrides.append((f"filter.{driver}.{attr}", ""))
    if len(overrides) > _MAX_FILTER_KEYS:
        raise WorktreeError("repository config defines too many filter entries")
    return overrides


class WorktreeManager:
    """Creates, tracks and safely removes git worktrees for one repository."""

    def __init__(
        self,
        repo: Path,
        *,
        worktrees_dir: Path | None = None,
        base_ref: str = "HEAD",
        git_binary: str = "git",
        timeout_s: float = 60.0,
    ) -> None:
        try:
            self.repo = repo.expanduser().resolve(strict=True)
        except OSError:
            raise WorktreeError(f"repository does not exist: {repo}") from None
        if not self.repo.is_dir():
            raise WorktreeError(f"repository is not a directory: {repo}")
        if not _valid_ref(base_ref):
            raise WorktreeError(f"invalid base ref for worktree: {base_ref!r}")
        self.base_ref = base_ref
        self.git_binary = git_binary
        self.timeout_s = timeout_s
        raw_dir = worktrees_dir if worktrees_dir is not None else self.repo / ".hx" / "worktrees"
        self.worktrees_dir = raw_dir.expanduser().resolve()
        if worktrees_dir is None and not self.worktrees_dir.is_relative_to(self.repo):
            raise WorktreeError("default worktrees directory resolved outside the repository")
        self._owned: set[str] = set()

    def path_for(self, name: str) -> Path:
        if not _NAME_RE.fullmatch(name) or name in {".", ".."}:
            raise WorktreeError(f"invalid worktree name: {name!r}")
        return self.worktrees_dir / name

    @property
    def owned(self) -> frozenset[str]:
        return frozenset(self._owned)

    async def _run_git(
        self, args: list[str], env: dict[str, str], cwd: Path
    ) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise WorktreeError(f"cannot start git: {exc}") from None
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), self.timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise WorktreeError(f"git timed out after {self.timeout_s:.0f}s") from None
        return (
            proc.returncode if proc.returncode is not None else 1,
            stdout_b.decode("utf-8", "replace"),
            stderr_b.decode("utf-8", "replace"),
        )

    @contextlib.asynccontextmanager
    async def _git_env(self) -> AsyncIterator[dict[str, str]]:
        with tempfile.TemporaryDirectory(prefix="hx-worktree-") as tmp_s:
            tmp = Path(tmp_s)
            empty_config = tmp / "gitconfig"
            empty_config.write_text("", encoding="utf-8")
            empty_hooks = tmp / "hooks"
            empty_hooks.mkdir()
            env = _host_env()
            env.update(
                {
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": str(empty_config),
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_PAGER": "cat",
                    "GIT_OPTIONAL_LOCKS": "0",
                }
            )
            settings: list[tuple[str, str]] = [
                ("core.hooksPath", str(empty_hooks)),
                ("core.fsmonitor", "false"),
                ("credential.helper", ""),
                ("protocol.ext.allow", "never"),
            ]
            code, out, err = await self._run_git(
                [
                    self.git_binary,
                    "config",
                    "--local",
                    "--includes",
                    "--name-only",
                    "--get-regexp",
                    r"^filter\.",
                ],
                env,
                self.repo,
            )
            if code not in (0, 1):
                detail = (err or out).strip()[:300]
                raise WorktreeError(f"cannot inspect repository config: {detail}")
            keys = [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []
            settings.extend(_filter_overrides(keys))
            if len(settings) > 1024:
                raise WorktreeError("repository config defines too many entries")
            env["GIT_CONFIG_COUNT"] = str(len(settings))
            for index, (key, value) in enumerate(settings):
                env[f"GIT_CONFIG_KEY_{index}"] = key
                env[f"GIT_CONFIG_VALUE_{index}"] = value
            yield env

    async def create(self, name: str, ref: str | None = None) -> Path:
        path = self.path_for(name)
        target_ref = self.base_ref if ref is None else ref
        if not _valid_ref(target_ref):
            raise WorktreeError(f"invalid ref for worktree: {target_ref!r}")
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        resolved_dir = self.worktrees_dir.resolve()
        if resolved_dir != self.worktrees_dir:
            raise WorktreeError("worktrees directory changed while creating a worktree")
        if os.path.lexists(path):
            raise WorktreeError(f"worktree path already exists: {name}")
        async with self._git_env() as env:
            code, out, err = await self._run_git(
                [
                    self.git_binary,
                    "worktree",
                    "add",
                    "--detach",
                    str(path),
                    target_ref,
                ],
                env,
                self.repo,
            )
        if code != 0:
            if os.path.lexists(path):
                with contextlib.suppress(OSError, WorktreeError):
                    _safe_rmtree(path)
            detail = (err or out).strip()[:400]
            raise WorktreeError(f"cannot create worktree '{name}': {detail}")
        self._owned.add(name)
        return path

    async def _prune(self) -> None:
        async with self._git_env() as env:
            code, out, err = await self._run_git(
                [self.git_binary, "worktree", "prune"], env, self.repo
            )
        if code != 0:
            detail = (err or out).strip()[:300]
            raise WorktreeError(f"git worktree prune failed: {detail}")

    async def remove(self, name: str) -> None:
        if name not in self._owned:
            raise WorktreeError(f"worktree is not owned by this manager: {name!r}")
        path = self.path_for(name)
        if os.path.lexists(path):
            _safe_rmtree(path)
        await self._prune()
        self._owned.discard(name)

    async def cleanup(self) -> None:
        errors: list[str] = []
        for name in sorted(self._owned):
            try:
                await self.remove(name)
            except (OSError, WorktreeError) as exc:
                errors.append(f"{name}: {exc}")
        if errors:
            raise WorktreeError("; ".join(errors))

    async def __aenter__(self) -> WorktreeManager:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.cleanup()


def _unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except PermissionError:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.unlink(path)


def _rmdir(path: Path) -> None:
    try:
        os.rmdir(path)
    except PermissionError:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.rmdir(path)


def _safe_rmtree(path: Path) -> None:
    """Delete a path without ever traversing symlinks or junctions."""
    if not os.path.lexists(path):
        return
    if os.path.isjunction(path):
        os.rmdir(path)
        return
    if path.is_symlink():
        if path.is_dir():
            os.rmdir(path)
        else:
            os.unlink(path)
        return
    if path.is_dir():
        with os.scandir(path) as entries:
            for entry in entries:
                _safe_rmtree(Path(entry.path))
        _rmdir(path)
    else:
        _unlink(path)

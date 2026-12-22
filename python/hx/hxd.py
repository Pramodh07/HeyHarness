"""Async JSON-RPC client for the `hxd` binary (newline-delimited over stdio)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from .models import (
    BashResult,
    EditResult,
    HxdInfo,
    ReadResult,
    RepoMapResult,
    RpcErrorBody,
    RpcRequest,
    RpcResponse,
    SearchResult,
)
from .wsl import WslError, hxd_env, serve_argv

# Generous per-line limit: read results can be up to --max-output bytes before
# JSON escaping. hxd clamps --max-output to 1 MB, so 16 MiB has ample headroom.
STREAM_LIMIT = 16 * 1024 * 1024


# Only this reduced set of non-secret host variables is passed to hxd / wsl.exe.
# Model keys, git tokens and unrelated host variables stay in this Python process;
# hxd builds the sandbox child env from this reduced set.
def _hxd_env() -> dict[str, str]:
    return hxd_env()


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ToolHost(Protocol):
    """The tool methods the agent loop and verifier use (implemented by HxdClient)."""

    async def read(
        self, path: str, start: int | None = None, end: int | None = None
    ) -> ReadResult: ...

    async def edit(
        self, path: str, old: str, new: str, replace_all: bool = False
    ) -> EditResult: ...

    async def bash(
        self, cmd: str, cwd: str | None = None, timeout_ms: int | None = None
    ) -> BashResult: ...

    async def search(
        self,
        pattern: str,
        glob: str | None = None,
        path: str | None = None,
        max_results: int | None = None,
        case_sensitive: bool = False,
    ) -> SearchResult: ...

    async def repo_map(
        self,
        glob: str | None = None,
        path: str | None = None,
        max_files: int | None = None,
        max_symbols: int | None = None,
    ) -> RepoMapResult: ...


def _parse_result[ModelT: BaseModel](
    model: type[ModelT], data: dict[str, Any], method: str
) -> ModelT:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise RpcError(
            -32099, f"malformed {method} result from hxd: {exc.error_count()} validation error(s)"
        ) from None


class HxdClient:
    """One `hxd serve` subprocess. Call `HxdClient.start(...)` to connect."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[RpcResponse]] = {}
        self._ready: asyncio.Future[HxdInfo] = asyncio.get_running_loop().create_future()
        self._stderr_tail = ""
        self.info = HxdInfo()
        self._closed = False
        self._closing = False
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    @classmethod
    async def start(
        cls,
        binary: str | os.PathLike[str] | None,
        root: str | os.PathLike[str],
        *,
        backend: str = "auto",
        shell: str = "auto",
        max_output: int = 24_000,
        timeout_cap_ms: int = 600_000,
        proxy_url: str | None = None,
        ready_timeout: float = 20.0,
        wsl_distro: str | None = None,
    ) -> HxdClient:
        display_binary = "hxd"
        if backend == "wsl":
            if wsl_distro is None:
                raise RpcError(-32099, "backend 'wsl' requires a distro name")
            if proxy_url is not None:
                raise RpcError(-32099, "--proxy-url is not supported with backend 'wsl'")
            try:
                argv = serve_argv(
                    wsl_distro,
                    str(root),
                    max_output=max_output,
                    timeout_cap_ms=timeout_cap_ms,
                )
            except WslError as exc:
                raise RpcError(-32099, str(exc)) from None
            env = hxd_env()
            display_binary = f"wsl://{wsl_distro}"
        else:
            if binary is None:
                raise RpcError(-32099, f"an hxd binary is required for backend '{backend}'")
            argv = [
                str(binary),
                "serve",
                "--root",
                str(root),
                "--backend",
                backend,
                "--shell",
                shell,
                "--max-output",
                str(int(max_output)),
                "--timeout-cap",
                str(int(timeout_cap_ms)),
            ]
            if proxy_url is not None:
                argv.extend(["--proxy-url", str(proxy_url)])
            env = _hxd_env()
            display_binary = str(binary)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=STREAM_LIMIT,
            )
        except OSError as exc:
            raise RpcError(-32099, f"cannot start hxd ({display_binary}): {exc}") from None
        client = cls(proc)
        try:
            client.info = await asyncio.wait_for(client._ready, ready_timeout)
        except TimeoutError:
            await client.close()
            raise RpcError(
                -32098, f"hxd did not become ready within {ready_timeout:.0f}s"
            ) from None
        except RpcError:
            await client.close()
            raise
        return client

    def _fail_all(self, error: RpcError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def _drain_stderr(self) -> None:
        stderr = self._proc.stderr
        if stderr is None:
            return
        try:
            while True:
                chunk = await stderr.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else chunk
                self._stderr_tail = (self._stderr_tail + text)[-4000:]
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _read_loop(self) -> None:
        stdout = self._proc.stdout
        assert stdout is not None  # noqa: S101 - pipes are created just above
        try:
            while True:
                line = await stdout.readline()
                if not line:
                    break
                try:
                    decoded: object = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(decoded, dict):
                    continue
                message: dict[str, Any] = decoded
                if "id" not in message and "method" in message:
                    if message.get("method") == "ready" and not self._ready.done():
                        self._complete_ready(message.get("params"))
                    continue
                response_id = message.get("id")
                if not isinstance(response_id, int):
                    continue
                future = self._pending.pop(response_id, None)
                if future is None or future.done():
                    continue
                try:
                    future.set_result(RpcResponse.model_validate(message))
                except ValidationError:
                    future.set_exception(RpcError(-32099, "malformed JSON-RPC response from hxd"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            self._fail_all(RpcError(-32099, f"hxd stdout reader failed: {exc}"))
        finally:
            with contextlib.suppress(Exception):
                await self._proc.wait()
            detail = self._stderr_tail.strip()
            error = RpcError(
                -32099,
                f"hxd exited (code {self._proc.returncode})"
                + (f": {detail[-600:]}" if detail else ""),
            )
            self._fail_all(error)
            if not self._ready.done():
                self._ready.set_exception(error)
                self._ready.exception()  # mark retrieved to avoid a warning

    def _complete_ready(self, params: object) -> None:
        try:
            self._ready.set_result(
                HxdInfo.model_validate(params if isinstance(params, dict) else {})
            )
        except ValidationError:
            self._ready.set_exception(RpcError(-32099, "malformed ready notification from hxd"))
            self._ready.exception()

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if self._closed:
            raise RpcError(-32099, "hxd client is closed")
        self._next_id += 1
        rid = self._next_id
        future: asyncio.Future[RpcResponse] = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        request = RpcRequest(id=rid, method=method, params=params or {})
        try:
            stdin = self._proc.stdin
            assert stdin is not None  # noqa: S101 - stdin pipe is created at start
            stdin.write((request.model_dump_json() + "\n").encode("utf-8"))
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            self._pending.pop(rid, None)
            raise RpcError(-32099, f"cannot write to hxd: {exc}") from None
        try:
            response = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            self._pending.pop(rid, None)
            raise RpcError(-32098, f"hxd did not answer '{method}' within {timeout:.0f}s") from None
        if response.error is not None:
            error: RpcErrorBody = response.error
            raise RpcError(error.code, error.message)
        return response.result if response.result is not None else {}

    async def read(self, path: str, start: int | None = None, end: int | None = None) -> ReadResult:
        params: dict[str, Any] = {"path": path}
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end
        return _parse_result(ReadResult, await self.call("read", params, timeout=30.0), "read")

    async def edit(self, path: str, old: str, new: str, replace_all: bool = False) -> EditResult:
        params: dict[str, Any] = {"path": path, "old": old, "new": new}
        if replace_all:
            params["replace_all"] = True
        return _parse_result(EditResult, await self.call("edit", params, timeout=30.0), "edit")

    async def bash(
        self, cmd: str, cwd: str | None = None, timeout_ms: int | None = None
    ) -> BashResult:
        params: dict[str, Any] = {"cmd": cmd}
        if cwd:
            params["cwd"] = cwd
        if timeout_ms is not None:
            params["timeout_ms"] = int(timeout_ms)
        # hxd kills the command at timeout_ms; allow a little extra for JSON-RPC.
        call_timeout = (int(timeout_ms) if timeout_ms is not None else 120_000) / 1000.0 + 20.0
        return _parse_result(
            BashResult, await self.call("bash", params, timeout=call_timeout), "bash"
        )

    async def search(
        self,
        pattern: str,
        glob: str | None = None,
        path: str | None = None,
        max_results: int | None = None,
        case_sensitive: bool = False,
    ) -> SearchResult:
        params: dict[str, Any] = {"pattern": pattern}
        if glob:
            params["glob"] = glob
        if path:
            params["path"] = path
        if max_results is not None:
            params["max_results"] = int(max_results)
        if case_sensitive:
            params["case_sensitive"] = True
        return _parse_result(
            SearchResult, await self.call("search", params, timeout=30.0), "search"
        )

    async def repo_map(
        self,
        glob: str | None = None,
        path: str | None = None,
        max_files: int | None = None,
        max_symbols: int | None = None,
    ) -> RepoMapResult:
        params: dict[str, Any] = {}
        if glob:
            params["glob"] = glob
        if path:
            params["path"] = path
        if max_files is not None:
            params["max_files"] = int(max_files)
        if max_symbols is not None:
            params["max_symbols"] = int(max_symbols)
        return _parse_result(
            RepoMapResult, await self.call("repo_map", params, timeout=30.0), "repo_map"
        )

    async def close(self) -> None:
        if self._closed or self._closing:
            return
        self._closing = True
        try:
            # Ask hxd to abort active sandboxed commands and stop serving.
            # A WSL client exit must not leave a command running in the distro.
            ready_ok = (
                self._ready.done()
                and not self._ready.cancelled()
                and self._ready.exception() is None
            )
            if ready_ok:
                with contextlib.suppress(Exception):
                    await self.call("shutdown", {}, timeout=2.0)
        finally:
            self._closed = True
        with contextlib.suppress(Exception):
            if self._proc.stdin is not None and not self._proc.stdin.is_closing():
                self._proc.stdin.close()
        try:
            await asyncio.wait_for(self._proc.wait(), 5.0)
        except Exception:
            # Only after the graceful window: kill wsl.exe/hxd.
            with contextlib.suppress(Exception):
                self._proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._proc.wait(), 5.0)
        for task in (self._reader, self._stderr_task):
            task.cancel()
        await asyncio.gather(self._reader, self._stderr_task, return_exceptions=True)
        self._fail_all(RpcError(-32099, "hxd client closed"))

    async def __aenter__(self) -> HxdClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def resolve_binary(explicit: str | None = None) -> Path:
    """Locate the hxd binary: --hxd, HX_HXD, repo build output, then PATH."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get("HX_HXD")
    if env:
        candidates.append(Path(env))
    repo = Path(__file__).resolve().parents[2]
    exe = "hxd.exe" if os.name == "nt" else "hxd"
    for profile in ("release", "debug"):
        candidates.append(repo / "rust" / "hxd" / "target" / profile / exe)
    found = shutil.which("hxd")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "hxd binary not found; build it with `cargo build --release` in rust/hxd, "
        "or pass --hxd / set HX_HXD"
    )

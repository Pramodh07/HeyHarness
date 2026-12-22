"""Verification gate: the model cannot finish until the configured check passes.

The check (for example `pytest -q` or `cargo test`) runs through hxd's `bash`
inside the same sandbox and workspace as everything else. Only failures are
returned, capped, so a passing gate costs zero context.
"""

from __future__ import annotations

from .format import format_bash
from .hxd import RpcError, ToolHost
from .types import GateResult


class Verifier:
    def __init__(self, hxd: ToolHost, command: str, timeout_ms: int = 600_000) -> None:
        self._hxd = hxd
        self._command = command
        self._timeout_ms = timeout_ms

    @property
    def command(self) -> str:
        return self._command

    async def check(self) -> GateResult:
        try:
            result = await self._hxd.bash(self._command, timeout_ms=self._timeout_ms)
        except RpcError as exc:
            return GateResult(False, f"verification gate could not run: {exc.message}")
        if result.exit_code == 0 and not result.timed_out:
            return GateResult(True, "")
        body = format_bash(result)
        return GateResult(
            False,
            f"Verification gate `{self._command}` failed. Fix the failures and continue; "
            f"you cannot finish until it passes.\n{body}",
        )

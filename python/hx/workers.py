"""Parallel worker orchestration: one git worktree and hxd session per task.

Every worker owns its worktree, context, telemetry file and verifier. The only
shared objects are the model gateway (calls are capped by one global semaphore)
and the git worktree manager. Results are returned in job order, so completion
order cannot change the aggregate.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .gateway import ModelCallLimiter, ModelGateway
from .hxd import HxdClient, RpcError
from .loop import Harness
from .prompt import build_system_prompt, tools_for_session
from .router import ModelRouter
from .skills import Skills
from .telemetry import Telemetry
from .types import RunResult
from .verifier import Verifier
from .worktrees import WorktreeManager


@dataclass(slots=True)
class WorkerJob:
    id: str
    prompt: str


@dataclass(slots=True)
class WorkerOutcome:
    id: str
    ok: bool
    text: str = ""
    reason: str = ""
    worktree: str | None = None
    result: RunResult | None = None
    error: str | None = None


@dataclass(slots=True)
class WorkerConfig:
    binary: Path
    repo: Path
    backend: str = "auto"
    shell: str = "auto"
    model: str | None = None
    strong_model: str | None = None
    escalate_after: int = 2
    max_turns: int = 30
    max_tokens: int | None = None
    max_result_chars: int = 24_000
    max_output: int = 24_000
    verify: str | None = None
    skills: bool = True
    skills_dirs: tuple[Path, ...] = ()
    price_in: float = 0.0
    price_out: float = 0.0
    strong_price_in: float | None = None
    strong_price_out: float | None = None
    telemetry: bool = True
    proxy_url: str | None = None
    max_workers: int = 4
    model_concurrency: int = 4
    base_ref: str = "HEAD"
    worktrees_dir: Path | None = None
    keep_worktrees: bool = False
    on_event: Callable[[str, str], None] | None = None


class ParallelWorkers:
    """Runs worker jobs concurrently, each in its own git worktree."""

    def __init__(
        self,
        config: WorkerConfig,
        manager: WorktreeManager | None = None,
    ) -> None:
        self.config = config
        self.manager = manager or WorktreeManager(
            config.repo,
            worktrees_dir=config.worktrees_dir,
            base_ref=config.base_ref,
        )

    def _event(self, job_id: str, line: str) -> None:
        if self.config.on_event is not None:
            self.config.on_event(job_id, line)

    def _router(self) -> ModelRouter | None:
        cfg = self.config
        if cfg.model and cfg.strong_model and cfg.model != cfg.strong_model:
            return ModelRouter(
                cheap=cfg.model,
                strong=cfg.strong_model,
                escalate_after=cfg.escalate_after,
            )
        return None

    def _model_prices(self) -> dict[str, tuple[float, float]] | None:
        cfg = self.config
        if not cfg.strong_model or cfg.strong_model == cfg.model:
            return None
        return {
            cfg.strong_model: (
                cfg.strong_price_in if cfg.strong_price_in is not None else cfg.price_in,
                cfg.strong_price_out if cfg.strong_price_out is not None else cfg.price_out,
            )
        }

    async def run(
        self,
        jobs: Sequence[WorkerJob],
        gateway: ModelGateway,
    ) -> list[WorkerOutcome]:
        if not jobs:
            return []
        ids = [job.id for job in jobs]
        if len(set(ids)) != len(ids):
            raise ValueError("worker job ids must be unique")
        cfg = self.config
        manager = self.manager
        limited = ModelCallLimiter(max(1, cfg.model_concurrency)).wrap(gateway)
        worker_sem = asyncio.Semaphore(max(1, cfg.max_workers))
        try:
            outcomes = await asyncio.gather(
                *(self._run_job(job, manager, limited, worker_sem) for job in jobs)
            )
        finally:
            if not cfg.keep_worktrees:
                await manager.cleanup()
        return list(outcomes)

    async def _run_job(
        self,
        job: WorkerJob,
        manager: WorktreeManager,
        gateway: ModelGateway,
        worker_sem: asyncio.Semaphore,
    ) -> WorkerOutcome:
        cfg = self.config
        async with worker_sem:
            worktree: Path | None = None
            hxd: HxdClient | None = None
            try:
                worktree = await manager.create(job.id)
                self._event(job.id, f"[worker {job.id}] worktree={worktree}")
                hxd = await HxdClient.start(
                    cfg.binary,
                    worktree,
                    backend=cfg.backend,
                    shell=cfg.shell,
                    max_output=cfg.max_output,
                    proxy_url=cfg.proxy_url,
                )
                shell_desc = hxd.info.shell or "bash"
                skills = (
                    Skills.discover(worktree, list(cfg.skills_dirs)) if cfg.skills else Skills()
                )
                system_prompt = build_system_prompt(shell_desc, cfg.verify, skills=bool(skills))
                prices = self._model_prices()
                telemetry = Telemetry(
                    worktree / ".hx" / "telemetry.jsonl" if cfg.telemetry else None,
                    cfg.price_in,
                    cfg.price_out,
                    prices,
                )
                verifier = Verifier(hxd, cfg.verify) if cfg.verify else None
                router = self._router()
                on_event: Callable[[str], None] | None = None
                if cfg.on_event is not None:

                    def _emit(line: str, job_id: str = job.id) -> None:
                        self._event(job_id, line)

                    on_event = _emit
                harness = Harness(
                    gateway=gateway,
                    hxd=hxd,
                    system_prompt=system_prompt,
                    model=cfg.model,
                    max_turns=cfg.max_turns,
                    max_tokens=cfg.max_tokens,
                    max_result_chars=cfg.max_result_chars,
                    verifier=verifier,
                    telemetry=telemetry,
                    broker=None,
                    on_event=on_event,
                    skills=skills,
                    tools=tools_for_session(bool(skills)),
                    router=router,
                )
                result = await harness.run(job.prompt)
                return WorkerOutcome(
                    id=job.id,
                    ok=result.ok,
                    text=result.text,
                    reason=result.reason,
                    worktree=str(worktree),
                    result=result,
                )
            except RpcError as exc:
                return WorkerOutcome(
                    id=job.id,
                    ok=False,
                    reason="error",
                    worktree=str(worktree) if worktree is not None else None,
                    error=f"hxd error: {exc.message}"[:500],
                )
            except Exception as exc:  # one failed worker must not abort the others
                return WorkerOutcome(
                    id=job.id,
                    ok=False,
                    reason="error",
                    worktree=str(worktree) if worktree is not None else None,
                    error=f"{type(exc).__name__}: {exc}"[:500],
                )
            finally:
                if hxd is not None:
                    await hxd.close()

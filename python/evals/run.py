"""Run eval suites against the real hxd sandbox and record the baseline metrics.

The default suite is a set of small tasks, each in a fresh workspace with a
verifier command. Two providers are supported:

- ``live`` calls any OpenAI-compatible endpoint using HX_BASE_URL/HX_API_KEY/HX_MODEL.
- ``scripted`` follows each task's deterministic plan without a model or network,
  which exercises the harness plumbing and produces an offline smoke baseline.

Every task runs the real loop, verifier gate, output cap and telemetry. A
summary JSON (solve rate, tokens, cached share, cost, latency, context size and
pruned chars) can be written with ``--out``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from hx.config import DEFAULT_BASE_URL, DEFAULT_MODEL
from hx.gateway import GatewayConfig, ModelCallLimiter, ModelGateway, OpenAICompatGateway
from hx.hxd import HxdClient, RpcError, resolve_binary
from hx.loop import Harness
from hx.prompt import build_system_prompt
from hx.router import ModelRouter
from hx.telemetry import Telemetry
from hx.types import RunResult
from hx.verifier import Verifier
from pydantic import ValidationError

from evals.models import EvalTask, SuiteSummary, TaskOutcome
from evals.scripted import ScriptedGateway

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parents[1]
DEFAULT_WORK_DIR = REPO_ROOT / "rust" / "hxd" / "target" / "evals"
SUITE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def load_suite(name: str) -> list[EvalTask]:
    """Load and validate a suite from python/evals/suites/<name>.json."""
    if not SUITE_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid suite name: {name!r}")
    path = EVALS_DIR / "suites" / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"unknown suite: {name}")
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read suite {name}: {exc}") from None
    if not isinstance(raw, list):
        raise ValueError(f"suite {name} must be a JSON array of tasks")
    raw_items: list[object] = raw
    if not raw_items:
        raise ValueError(f"suite {name} is empty")
    tasks: list[EvalTask] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValueError(f"suite {name} task #{index} must be a JSON object")
        try:
            task = EvalTask.model_validate(item)
        except ValidationError as exc:
            raise ValueError(f"suite {name} task #{index} is invalid: {exc}") from None
        if task.id in seen:
            raise ValueError(f"suite {name} has duplicate task id: {task.id}")
        seen.add(task.id)
        tasks.append(task)
    return tasks


def summarize(
    *,
    suite: str,
    provider: str,
    model: str,
    backend: str,
    price_in_per_mtok: float,
    price_out_per_mtok: float,
    started_at: datetime,
    outcomes: list[TaskOutcome],
    workers: int = 1,
    model_concurrency: int = 4,
    strong_model: str | None = None,
    strong_price_in_per_mtok: float | None = None,
    strong_price_out_per_mtok: float | None = None,
) -> SuiteSummary:
    total = len(outcomes)
    solved = sum(1 for outcome in outcomes if outcome.solved)
    total_input = sum(outcome.input_tokens for outcome in outcomes)
    total_output = sum(outcome.output_tokens for outcome in outcomes)
    total_cached = sum(outcome.cached_tokens for outcome in outcomes)
    total_cost = sum(outcome.cost_usd for outcome in outcomes)
    total_duration = sum(outcome.duration_ms for outcome in outcomes)
    total_tool_calls = sum(outcome.tool_calls for outcome in outcomes)
    total_tool_ms = sum(outcome.tool_ms for outcome in outcomes)
    total_context = sum(outcome.context_chars for outcome in outcomes)
    total_pruned = sum(outcome.pruned_chars for outcome in outcomes)
    total_escalations = sum(outcome.escalations for outcome in outcomes)
    escalated_tasks = sum(1 for outcome in outcomes if outcome.escalations > 0)
    model_turns: dict[str, int] = {}
    for outcome in outcomes:
        for name, count in outcome.model_turns.items():
            model_turns[name] = model_turns.get(name, 0) + count
    return SuiteSummary(
        suite=suite,
        provider=provider,
        model=model,
        strong_model=strong_model,
        backend=backend,
        price_in_per_mtok=price_in_per_mtok,
        price_out_per_mtok=price_out_per_mtok,
        strong_price_in_per_mtok=strong_price_in_per_mtok,
        strong_price_out_per_mtok=strong_price_out_per_mtok,
        workers=workers,
        model_concurrency=model_concurrency,
        started_at=started_at,
        total=total,
        solved=solved,
        solve_rate=solved / total if total else 0.0,
        total_input_tokens=total_input,
        total_output_tokens=total_output,
        total_cached_tokens=total_cached,
        cached_share=total_cached / total_input if total_input else 0.0,
        total_cost_usd=round(total_cost, 6),
        cost_per_solved_task=round(total_cost / solved, 6) if solved else None,
        total_duration_ms=total_duration,
        avg_duration_ms=total_duration / total if total else 0.0,
        total_tool_calls=total_tool_calls,
        total_tool_ms=total_tool_ms,
        avg_tool_call_ms=total_tool_ms / total_tool_calls if total_tool_calls else None,
        avg_input_tokens_per_task=total_input / total if total else 0.0,
        avg_output_tokens_per_task=total_output / total if total else 0.0,
        avg_context_chars=total_context / total if total else 0.0,
        total_pruned_chars=total_pruned,
        total_escalations=total_escalations,
        escalated_tasks=escalated_tasks,
        model_turns=model_turns,
        outcomes=outcomes,
    )


def _prepare_workspace(task: EvalTask, task_dir: Path) -> None:
    if task_dir.exists():
        shutil.rmtree(task_dir)
    task_dir.mkdir(parents=True)
    for rel, content in task.files.items():
        dest = task_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8", newline="")


def _redact(text: str, secrets: list[str]) -> str:
    safe = text
    for secret in secrets:
        if secret:
            safe = safe.replace(secret, "[REDACTED]")
    return safe


def _error_outcome(task_id: str, message: str, secrets: list[str]) -> TaskOutcome:
    return TaskOutcome(
        id=task_id,
        solved=False,
        reason="error",
        error=_redact(message, secrets)[:500],
    )


def _outcome(task_id: str, result: RunResult) -> TaskOutcome:
    return TaskOutcome(
        id=task_id,
        solved=result.ok and result.reason == "done",
        reason=result.reason,
        turns=result.turns,
        tool_calls=result.tool_calls,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        cached_tokens=result.usage.cached_tokens,
        cost_usd=round(result.cost_usd, 6),
        duration_ms=result.duration_ms,
        tool_ms=result.tool_ms,
        context_chars=result.context_chars,
        pruned_chars=result.pruned_chars,
        model_turns=result.model_turns,
        escalations=result.escalations,
    )


async def _run_one(
    task: EvalTask,
    *,
    suite: str,
    provider: str,
    binary: Path,
    work_dir: Path,
    backend: str,
    shell: str,
    live_gateway: ModelGateway | None,
    model: str,
    strong_model: str | None,
    model_prices: dict[str, tuple[float, float]],
    limiter: ModelCallLimiter | None,
    max_turns: int,
    max_tokens: int | None,
    max_result_chars: int,
    max_output: int,
    price_in: float,
    price_out: float,
    secrets: list[str],
) -> tuple[TaskOutcome, str | None]:
    task_dir = (work_dir / suite / task.id).resolve()
    root = work_dir.resolve()
    if not task_dir.is_relative_to(root):
        return _error_outcome(task.id, "task workspace escaped work dir", secrets), None
    try:
        _prepare_workspace(task, task_dir)
    except OSError as exc:
        return _error_outcome(task.id, f"workspace error: {exc}", secrets), None

    hxd: HxdClient | None = None
    backend_name: str | None = None
    outcome: TaskOutcome
    try:
        hxd = await HxdClient.start(
            binary, task_dir, backend=backend, shell=shell, max_output=max_output
        )
        backend_name = hxd.info.backend or backend
        system_prompt = build_system_prompt(hxd.info.shell or shell, task.verify)
        base_gateway: ModelGateway
        if provider == "scripted":
            base_gateway = ScriptedGateway(task.scripted, model=model)
        elif live_gateway is not None:
            base_gateway = live_gateway
        else:
            raise RuntimeError("live gateway is not configured")
        gateway = limiter.wrap(base_gateway) if limiter is not None else base_gateway
        router = (
            ModelRouter(cheap=model, strong=strong_model)
            if strong_model and strong_model != model
            else None
        )
        telemetry = Telemetry(
            task_dir / ".hx" / "telemetry.jsonl", price_in, price_out, model_prices or None
        )
        harness = Harness(
            gateway=gateway,
            hxd=hxd,
            system_prompt=system_prompt,
            model=model,
            max_turns=max_turns,
            max_tokens=max_tokens,
            max_result_chars=max_result_chars,
            verifier=Verifier(hxd, task.verify),
            telemetry=telemetry,
            router=router,
        )
        outcome = _outcome(task.id, await harness.run(task.prompt))
    except RpcError as exc:
        outcome = _error_outcome(task.id, f"hxd error: {exc.message}", secrets)
    except Exception as exc:  # one broken task must not abort the whole suite
        outcome = _error_outcome(task.id, f"{type(exc).__name__}: {exc}", secrets)
    finally:
        if hxd is not None:
            await hxd.close()
    return outcome, backend_name


async def run_suite(
    tasks: list[EvalTask],
    *,
    suite: str,
    provider: str,
    binary: Path,
    work_dir: Path = DEFAULT_WORK_DIR,
    backend: str = "auto",
    shell: str = "auto",
    model: str | None = None,
    strong_model: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    api_key: str = "",
    workers: int = 1,
    model_concurrency: int = 4,
    max_turns: int = 15,
    max_tokens: int | None = None,
    max_result_chars: int = 24_000,
    max_output: int = 24_000,
    price_in: float = 0.0,
    price_out: float = 0.0,
    strong_price_in: float | None = None,
    strong_price_out: float | None = None,
    on_task: Callable[[TaskOutcome], None] | None = None,
) -> SuiteSummary:
    """Run tasks (up to `workers` at a time) and return the summary in task order."""
    if provider not in ("live", "scripted"):
        raise ValueError(f"unknown provider: {provider}")
    if not tasks:
        raise ValueError("no tasks to run")
    task_ids = [task.id for task in tasks]
    if len(set(task_ids)) != len(task_ids):
        raise ValueError("task ids must be unique")
    started_at = datetime.now(UTC)
    resolved_work_dir = work_dir.resolve()
    resolved_work_dir.mkdir(parents=True, exist_ok=True)

    primary = (
        model if model is not None else ("scripted" if provider == "scripted" else DEFAULT_MODEL)
    )
    strong = strong_model if strong_model and strong_model != primary else None
    effective_strong_in = strong_price_in if strong_price_in is not None else price_in
    effective_strong_out = strong_price_out if strong_price_out is not None else price_out
    model_prices: dict[str, tuple[float, float]] = {}
    if strong is not None:
        model_prices[strong] = (effective_strong_in, effective_strong_out)

    worker_count = max(1, workers)
    concurrency = max(1, model_concurrency)
    limiter = ModelCallLimiter(concurrency)
    worker_sem = asyncio.Semaphore(worker_count)

    live_gateway: OpenAICompatGateway | None = None
    if provider == "live":
        live_gateway = OpenAICompatGateway(
            GatewayConfig(
                base_url=base_url,
                api_key=api_key,
                model=primary,
                max_tokens=max_tokens,
            )
        )
    secrets = [api_key] if api_key else []
    backends: set[str] = set()

    async def _guarded(task: EvalTask) -> TaskOutcome:
        async with worker_sem:
            outcome, backend_name = await _run_one(
                task,
                suite=suite,
                provider=provider,
                binary=binary,
                work_dir=resolved_work_dir,
                backend=backend,
                shell=shell,
                live_gateway=live_gateway,
                model=primary,
                strong_model=strong,
                model_prices=model_prices,
                limiter=limiter,
                max_turns=max_turns,
                max_tokens=max_tokens,
                max_result_chars=max_result_chars,
                max_output=max_output,
                price_in=price_in,
                price_out=price_out,
                secrets=secrets,
            )
        if backend_name:
            backends.add(backend_name)
        if on_task is not None:
            on_task(outcome)
        return outcome

    try:
        outcomes = list(await asyncio.gather(*(_guarded(task) for task in tasks)))
    finally:
        if live_gateway is not None:
            await live_gateway.aclose()

    if len(backends) == 1:
        backend_label = next(iter(backends))
    elif backends:
        backend_label = "mixed"
    else:
        backend_label = backend
    return summarize(
        suite=suite,
        provider=provider,
        model=primary,
        backend=backend_label,
        price_in_per_mtok=price_in,
        price_out_per_mtok=price_out,
        started_at=started_at,
        outcomes=outcomes,
        workers=worker_count,
        model_concurrency=concurrency,
        strong_model=strong,
        strong_price_in_per_mtok=effective_strong_in if strong is not None else None,
        strong_price_out_per_mtok=effective_strong_out if strong is not None else None,
    )


def _env_float(name: str) -> float:
    try:
        return float(os.environ.get(name, "") or 0.0)
    except ValueError:
        return 0.0


def _env_float_opt(name: str) -> float | None:
    raw = os.environ.get(name, "")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evals.run",
        description="Run an eval suite against the hxd sandbox and record metrics.",
    )
    parser.add_argument("--suite", default="default", help="suite name under python/evals/suites")
    parser.add_argument(
        "--provider",
        choices=["live", "scripted"],
        default="live",
        help="live model endpoint or deterministic scripted provider (default: live)",
    )
    parser.add_argument("--out", type=Path, default=None, help="write the summary JSON here")
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=DEFAULT_WORK_DIR,
        help="directory for per-task workspaces (default: rust/hxd/target/evals)",
    )
    parser.add_argument("--hxd", default=None, help="path to the hxd binary (env HX_HXD)")
    parser.add_argument("--backend", default="auto", choices=["auto", "identity", "sandbox"])
    parser.add_argument("--shell", default="auto", help="auto | bash | cmd | path")
    parser.add_argument("--model", default=None, help="model name (env HX_MODEL)")
    parser.add_argument(
        "--strong-model",
        default=None,
        help="strong model to escalate to after two failed gate runs (env HX_STRONG_MODEL)",
    )
    parser.add_argument("--base-url", default=None, help="OpenAI-compatible URL (env HX_BASE_URL)")
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="number of tasks to run concurrently, each in its own workspace (default 1)",
    )
    parser.add_argument(
        "--model-concurrency",
        type=int,
        default=4,
        help="global cap on concurrent model calls across workers (default 4)",
    )
    parser.add_argument("--max-turns", type=int, default=15, help="maximum model turns per task")
    parser.add_argument("--max-tokens", type=int, default=None, help="max output tokens per call")
    parser.add_argument("--max-result-chars", type=int, default=24_000)
    parser.add_argument("--max-output", type=int, default=24_000)
    parser.add_argument(
        "--price-in", type=float, default=None, help="USD per 1M input tokens (env HX_PRICE_IN)"
    )
    parser.add_argument(
        "--price-out", type=float, default=None, help="USD per 1M output tokens (env HX_PRICE_OUT)"
    )
    parser.add_argument(
        "--strong-price-in",
        type=float,
        default=None,
        help="USD per 1M input tokens for the strong model (env HX_STRONG_PRICE_IN)",
    )
    parser.add_argument(
        "--strong-price-out",
        type=float,
        default=None,
        help="USD per 1M output tokens for the strong model (env HX_STRONG_PRICE_OUT)",
    )
    parser.add_argument("--quiet", "-q", action="store_true", help="suppress per-task progress")
    return parser


def _format_money(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.6f}"


def _format_ms(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}"


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        tasks = load_suite(str(args.suite))
    except ValueError as exc:
        print(f"evals: {exc}", file=sys.stderr)
        return 2
    explicit = args.hxd if isinstance(args.hxd, str) else None
    try:
        binary = resolve_binary(explicit)
    except FileNotFoundError as exc:
        print(f"evals: {exc}", file=sys.stderr)
        return 2

    base_url = str(args.base_url or os.environ.get("HX_BASE_URL") or DEFAULT_BASE_URL)
    api_key = (
        os.environ.get("HX_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
        if args.provider == "live"
        else ""
    )
    explicit_model = args.model or os.environ.get("HX_MODEL")
    if explicit_model:
        model = str(explicit_model)
    else:
        model = DEFAULT_MODEL if args.provider == "live" else "scripted"
    strong_raw = args.strong_model or os.environ.get("HX_STRONG_MODEL") or ""
    strong_model = str(strong_raw) if strong_raw else None
    price_in = float(args.price_in) if args.price_in is not None else _env_float("HX_PRICE_IN")
    price_out = float(args.price_out) if args.price_out is not None else _env_float("HX_PRICE_OUT")
    strong_price_in = (
        float(args.strong_price_in)
        if args.strong_price_in is not None
        else _env_float_opt("HX_STRONG_PRICE_IN")
    )
    strong_price_out = (
        float(args.strong_price_out)
        if args.strong_price_out is not None
        else _env_float_opt("HX_STRONG_PRICE_OUT")
    )
    quiet = bool(args.quiet)

    def _progress(outcome: TaskOutcome) -> None:
        if quiet:
            return
        status = "PASS" if outcome.solved else "FAIL"
        detail = f" error={outcome.error}" if outcome.error else ""
        print(
            f"[eval] {status} {outcome.id} turns={outcome.turns} "
            f"tool_calls={outcome.tool_calls} reason={outcome.reason}{detail}",
            file=sys.stderr,
            flush=True,
        )

    try:
        summary = asyncio.run(
            run_suite(
                tasks,
                suite=str(args.suite),
                provider=str(args.provider),
                binary=binary,
                work_dir=Path(args.work_dir),
                backend=str(args.backend),
                shell=str(args.shell),
                model=model,
                strong_model=strong_model,
                base_url=base_url,
                api_key=api_key,
                workers=int(args.workers),
                model_concurrency=int(args.model_concurrency),
                max_turns=int(args.max_turns),
                max_tokens=int(args.max_tokens) if args.max_tokens is not None else None,
                max_result_chars=int(args.max_result_chars),
                max_output=int(args.max_output),
                price_in=price_in,
                price_out=price_out,
                strong_price_in=strong_price_in,
                strong_price_out=strong_price_out,
                on_task=_progress,
            )
        )
    except KeyboardInterrupt:
        return 130
    except ValueError as exc:
        print(f"evals: {exc}", file=sys.stderr)
        return 2

    print(
        f"[eval] {summary.suite}: {summary.solved}/{summary.total} solved "
        f"({summary.solve_rate:.1%}) | tokens in={summary.total_input_tokens} "
        f"out={summary.total_output_tokens} cached={summary.cached_share:.1%} | "
        f"cost={_format_money(summary.total_cost_usd)} "
        f"cost/solved={_format_money(summary.cost_per_solved_task)} | "
        f"avg_duration_ms={_format_ms(summary.avg_duration_ms)} "
        f"avg_tool_call_ms={_format_ms(summary.avg_tool_call_ms)} | "
        f"workers={summary.workers} escalations={summary.total_escalations}"
        + (f" router={summary.model}->{summary.strong_model}" if summary.strong_model else "")
    )
    if args.out is not None:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(summary.model_dump_json(indent=2) + "\n", encoding="utf-8")
        print(f"[eval] summary written to {out_path}")
    return 0 if summary.solved == summary.total else 1


if __name__ == "__main__":
    raise SystemExit(main())

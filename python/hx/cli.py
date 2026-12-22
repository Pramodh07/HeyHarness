"""Command-line entry point: `hx run`, `hx doctor`, `hx setup`, `hx version`."""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from . import __version__, wsl
from .batch import BatchError, batch_payload, dump_batch_payload, load_batch_jobs
from .broker import Broker
from .config import DEFAULT_BASE_URL, DEFAULT_MODEL, Settings, settings_from_args
from .gateway import GatewayConfig, OpenAICompatGateway
from .hxd import HxdClient, RpcError, resolve_binary
from .loop import Harness
from .prompt import build_system_prompt, tools_for_session
from .proxy import AllowlistProxy, parse_allow_host
from .router import ModelRouter
from .skills import Skills
from .telemetry import Telemetry
from .tui import TerminalUI
from .verifier import Verifier
from .workers import ParallelWorkers, WorkerConfig, WorkerJob
from .worktrees import WorktreeError
from .wsl import WslError


def _add_runtime_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--workspace", default=".", help="workspace directory (default: current directory)"
    )
    parser.add_argument("--model", default=None, help="model name (env HX_MODEL)")
    parser.add_argument(
        "--strong-model",
        default=None,
        help=(
            "strong model to escalate to after two failed gate runs; routing is off "
            "unless this differs from --model (env HX_STRONG_MODEL)"
        ),
    )
    parser.add_argument(
        "--base-url", default=None, help="OpenAI-compatible API base URL (env HX_BASE_URL)"
    )
    parser.add_argument(
        "--verify",
        default=None,
        help='command the verification gate must pass, e.g. "pytest -q"',
    )
    parser.add_argument(
        "--max-turns", type=int, default=30, help="maximum model turns (default 30)"
    )
    parser.add_argument(
        "--max-tokens", type=int, default=None, help="max output tokens per model call"
    )
    parser.add_argument(
        "--max-output", type=int, default=24_000, help="byte cap per hxd stream (default 24000)"
    )
    parser.add_argument(
        "--max-result-chars",
        type=int,
        default=24_000,
        help="char cap per tool result in context (default 24000)",
    )
    parser.add_argument(
        "--backend",
        default="auto",
        choices=["auto", "identity", "sandbox", "wsl"],
        help=(
            "sandbox backend: auto, identity (no isolation), sandbox, or wsl "
            "(dedicated WSL2 distro; v2.0 single-session run only)"
        ),
    )
    parser.add_argument(
        "--wsl-distro",
        default=None,
        help="WSL distro for --backend wsl (env HX_WSL_DISTRO; default hx-sandbox)",
    )
    parser.add_argument("--shell", default="auto", help="auto | bash | cmd | path")
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="HOST[:PORT]",
        help=(
            "allow sandbox commands through the host proxy to HOST (default ports 80/443) "
            "or HOST:PORT; repeatable. Off unless given."
        ),
    )
    parser.add_argument(
        "--allow-git-host",
        action="append",
        default=[],
        metavar="HOST",
        help=(
            "allow broker git_push to https remotes on HOST; repeatable "
            "(also env HX_BROKER_GIT_HOSTS, comma-separated)"
        ),
    )
    parser.add_argument(
        "--skills-dir",
        action="append",
        default=[],
        metavar="DIR",
        help=(
            "extra trusted skill directory; repeatable. The workspace "
            ".opencode/skills directory is used by default"
        ),
    )
    parser.add_argument(
        "--no-skills",
        action="store_true",
        help="do not discover or expose skills for this session",
    )
    parser.add_argument("--hxd", default=None, help="path to the hxd binary (env HX_HXD)")
    parser.add_argument(
        "--no-telemetry", action="store_true", help="do not write .hx/telemetry.jsonl"
    )
    parser.add_argument(
        "--quiet", "-q", action="store_true", help="suppress progress lines on stderr"
    )


def _add_parallel_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="maximum concurrent worker sessions (default 4)",
    )
    parser.add_argument(
        "--model-concurrency",
        type=int,
        default=4,
        help="global cap on concurrent model calls across workers (default 4)",
    )
    parser.add_argument("--base-ref", default="HEAD", help="git ref each worktree starts from")
    parser.add_argument(
        "--worktrees-dir",
        default=None,
        help="directory for worker worktrees (default: <repo>/.hx/worktrees)",
    )
    parser.add_argument(
        "--keep-worktrees",
        action="store_true",
        help="leave worker worktrees on disk after the run (not cleaned up)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hx",
        description="Coding harness orchestrator. Runs a model loop against hxd's sandboxed tools.",
    )
    parser.add_argument("--version", action="version", version=f"hx {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run one task to completion")
    run.add_argument("task", help="the task for the agent")
    _add_runtime_options(run)
    run.add_argument(
        "--tui",
        action="store_true",
        help=(
            "stream model text and show live turn/token/cost status; restores the "
            "terminal on finish or Ctrl+C"
        ),
    )

    par = sub.add_parser(
        "parallel", help="run several tasks concurrently, each in its own git worktree"
    )
    par.add_argument("tasks", nargs="+", help="one or more tasks to run in parallel")
    _add_runtime_options(par)
    _add_parallel_options(par)

    batch = sub.add_parser(
        "batch", help="run tasks from a JSON file in worktrees; prints machine-readable JSON"
    )
    batch.add_argument("tasks_file", help='JSON array of {"id"?, "prompt"} task objects')
    _add_runtime_options(batch)
    _add_parallel_options(batch)

    doc = sub.add_parser("doctor", help="check hxd, the sandbox and model settings")
    doc.add_argument("--workspace", default=".")
    doc.add_argument("--hxd", default=None)
    doc.add_argument(
        "--wsl",
        action="store_true",
        help="run the read-only WSL2 preflight instead of the Windows host check",
    )
    doc.add_argument(
        "--distro",
        default=None,
        help="WSL distro for --wsl (env HX_WSL_DISTRO; default hx-sandbox)",
    )

    setup = sub.add_parser(
        "setup", help="provision the sandbox identity (runs `hxd setup`; needs elevation)"
    )
    setup.add_argument("rest", nargs=argparse.REMAINDER)

    sub.add_parser(
        "uninstall", help="remove the sandbox identity (runs `hxd uninstall`; needs elevation)"
    )
    sub.add_parser("version", help="print the hx version")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command: object = getattr(args, "command", None)
    if command == "run":
        try:
            return asyncio.run(_run_task(args))
        except KeyboardInterrupt:
            return 130
    if command == "parallel":
        return asyncio.run(_run_parallel(args))
    if command == "batch":
        try:
            return asyncio.run(_run_batch(args))
        except KeyboardInterrupt:
            return 130
    if command == "doctor":
        return _cmd_doctor(args)
    if command == "setup":
        rest: object = getattr(args, "rest", [])
        extra = [str(item) for item in rest] if isinstance(rest, list) else []
        return _passthrough(None, "setup", extra)
    if command == "uninstall":
        return _passthrough(None, "uninstall", [])
    if command == "version":
        print(f"hx {__version__}")
        return 0
    parser.print_help()
    return 2


def _maybe_binary(hxd: str | None) -> str | None:
    try:
        return str(resolve_binary(hxd))
    except FileNotFoundError as exc:
        print(f"hx: {exc}", file=sys.stderr)
        return None


def _passthrough(hxd: str | None, command: str, extra: list[str]) -> int:
    binary = _maybe_binary(hxd)
    if binary is None:
        return 2
    try:
        return subprocess.call([binary, command, *extra])
    except OSError as exc:
        print(f"hx: cannot run {binary}: {exc}", file=sys.stderr)
        return 2


def _print_model_settings() -> None:
    print("model settings:")
    base_url = os.environ.get("HX_BASE_URL") or DEFAULT_BASE_URL
    model = os.environ.get("HX_MODEL") or DEFAULT_MODEL
    key_set = bool(os.environ.get("HX_API_KEY") or os.environ.get("OPENAI_API_KEY"))
    strong = os.environ.get("HX_STRONG_MODEL")
    print(f"  base_url:          {base_url}")
    print(f"  model:             {model}")
    print(f"  strong_model:      {strong or '(routing off)'}")
    print(
        f"  api_key:           {'set' if key_set else 'MISSING (set HX_API_KEY or OPENAI_API_KEY)'}"
    )


def _cmd_doctor(args: argparse.Namespace) -> int:
    if getattr(args, "wsl", False) is True:
        return _cmd_doctor_wsl(args)
    hxd_arg: object = getattr(args, "hxd", None)
    ws_arg: object = getattr(args, "workspace", ".")
    binary = _maybe_binary(hxd_arg if isinstance(hxd_arg, str) else None)
    if binary is None:
        return 2
    workspace = ws_arg if isinstance(ws_arg, str) else "."
    print(f"hxd binary: {binary}")
    sys.stdout.flush()
    rc = subprocess.call([binary, "doctor", "--root", workspace])
    _print_model_settings()
    return rc


def _cmd_doctor_wsl(args: argparse.Namespace) -> int:
    distro_arg: object = getattr(args, "distro", None)
    ws_arg: object = getattr(args, "workspace", ".")
    try:
        distro = wsl.resolve_wsl_distro(distro_arg if isinstance(distro_arg, str) else None)
        linux_workspace = wsl.validate_linux_workspace(ws_arg if isinstance(ws_arg, str) else ".")
    except WslError as exc:
        print(f"hx: {exc}", file=sys.stderr)
        return 2
    report = wsl.preflight(distro, linux_workspace, telemetry=True, skills=True)
    print(f"hx doctor (WSL2 backend, distro {distro})")
    for line in report.lines():
        print(f"  {line}")
    _print_model_settings()
    return 0 if report.ok else 2


def _reject_wsl_workers(args: argparse.Namespace, command: str) -> int | None:
    if getattr(args, "backend", None) == "wsl":
        print(
            f"hx: --backend wsl is not supported for `hx {command}` in v2.0 "
            "(single-session `hx run` only; rejected)",
            file=sys.stderr,
        )
        return 2
    return None


async def _run_task(args: argparse.Namespace) -> int:
    raw_args = vars(args)
    try:
        s = settings_from_args(args)
    except WslError as exc:
        print(f"hx: {exc}", file=sys.stderr)
        return 2
    wsl_mode = s.backend == "wsl"
    binary: str | None
    wsl_distro: str | None = None
    linux_workspace: str | None = None
    if wsl_mode:
        # Fail closed before the model gateway or any run state is created.
        if s.wsl_distro is None or s.linux_workspace is None:  # pragma: no cover - config invariant
            return 2
        wsl_distro = s.wsl_distro
        linux_workspace = s.linux_workspace
        report = await asyncio.to_thread(
            wsl.preflight,
            wsl_distro,
            linux_workspace,
            telemetry=s.telemetry,
            skills=s.skills,
        )
        if not report.ok:
            for line in report.failure_lines():
                print(f"hx: {line}", file=sys.stderr)
            print(
                "hx: WSL2 preflight failed; provision/check the distro (see docs/wsl2-backend.md)",
                file=sys.stderr,
            )
            return 2
        binary = None
    else:
        binary = _maybe_binary(s.hxd)
        if binary is None:
            return 2
        if not s.workspace.is_dir():
            print(f"hx: workspace is not a directory: {s.workspace}", file=sys.stderr)
            return 2
    try:
        rules = [parse_allow_host(item) for item in s.allow_hosts]
    except ValueError as exc:
        print(f"hx: {exc}", file=sys.stderr)
        return 2
    raw_task: object = raw_args.get("task")
    task = raw_task if isinstance(raw_task, str) else ""

    proxy = AllowlistProxy(rules) if rules else None
    proxy_url: str | None = None
    if proxy is not None:
        try:
            proxy_url = await proxy.start()
        except OSError as exc:
            print(f"hx: cannot start network proxy: {exc}", file=sys.stderr)
            return 2

    gateway: OpenAICompatGateway | None = None
    hxd: HxdClient | None = None
    try:
        gateway = OpenAICompatGateway(
            GatewayConfig(
                base_url=s.base_url,
                api_key=s.api_key,
                model=s.model,
                max_tokens=s.max_tokens,
            )
        )
        try:
            if wsl_mode:
                assert wsl_distro is not None and linux_workspace is not None  # noqa: S101
                hxd = await HxdClient.start(
                    None,
                    linux_workspace,
                    backend="wsl",
                    shell="bash",
                    max_output=s.max_output,
                    wsl_distro=wsl_distro,
                )
                # Fail-closed handshake: JSON-RPC ping must answer and the
                # sandbox backend must be the Linux bubblewrap one.
                await hxd.call("ping", {}, timeout=10.0)
                if hxd.info.backend != "linux-bwrap":
                    print(
                        f"hx: unexpected WSL hxd backend {hxd.info.backend!r} "
                        "(expected 'linux-bwrap')",
                        file=sys.stderr,
                    )
                    return 2
            else:
                hxd = await HxdClient.start(
                    binary,
                    s.workspace,
                    backend=s.backend,
                    shell=s.shell,
                    max_output=s.max_output,
                    proxy_url=proxy_url,
                )
        except RpcError as exc:
            print(f"hx: cannot start hxd: {exc.message}", file=sys.stderr)
            return 2

        shell_desc = hxd.info.shell or "bash"
        skills = (
            Skills.discover(s.workspace, [Path(item) for item in s.skills_dirs])
            if s.skills
            else Skills()
        )
        system_prompt = build_system_prompt(shell_desc, s.verify, skills=bool(skills))
        router: ModelRouter | None = None
        model_prices: dict[str, tuple[float, float]] | None = None
        if s.strong_model and s.strong_model != s.model:
            router = ModelRouter(cheap=s.model, strong=s.strong_model)
            model_prices = {
                s.strong_model: (
                    s.strong_price_in if s.strong_price_in is not None else s.price_in,
                    s.strong_price_out if s.strong_price_out is not None else s.price_out,
                )
            }
        telemetry = Telemetry(
            s.workspace / ".hx" / "telemetry.jsonl" if s.telemetry else None,
            s.price_in,
            s.price_out,
            model_prices,
        )
        verifier = Verifier(hxd, s.verify) if s.verify else None
        broker = Broker(s.workspace, allowed_git_hosts=s.git_hosts)
        use_tui = getattr(args, "tui", False) is True
        ui = TerminalUI() if use_tui else None
        on_event: Callable[[str], None] | None = None
        if ui is not None:
            on_event = ui.on_event
        elif not s.quiet:

            def _print_event(line: str) -> None:
                print(line, file=sys.stderr, flush=True)

            on_event = _print_event
        routing = f"strong={s.strong_model}" if router is not None else "routing=off"
        banner = (
            f"[hx] backend={hxd.info.backend} shell={shell_desc} "
            f"model={s.model} {routing} verify={s.verify or 'none'} "
            f"proxy={'on' if proxy is not None else 'off'} skills={len(skills)}"
        )
        if on_event is not None:
            if ui is not None:
                ui.start(task)
            on_event(banner)
        harness = Harness(
            gateway=gateway,
            hxd=hxd,
            system_prompt=system_prompt,
            model=s.model,
            max_turns=s.max_turns,
            max_tokens=s.max_tokens,
            max_result_chars=s.max_result_chars,
            verifier=verifier,
            telemetry=telemetry,
            broker=broker,
            on_event=on_event,
            skills=skills,
            tools=tools_for_session(bool(skills)),
            router=router,
            on_delta=ui.on_delta if ui is not None else None,
            on_turn=ui.on_turn if ui is not None else None,
        )
        if ui is not None:
            try:
                result = await harness.run(task)
            except asyncio.CancelledError:
                ui.cancel()
                return 130
            except BaseException:
                ui.cancel()
                raise
            ui.finish(result)
            return 0 if result.ok else 1
        result = await harness.run(task)
        if on_event is not None:
            on_event(
                f"[done] ok={result.ok} reason={result.reason} turns={result.turns} "
                f"tool_calls={result.tool_calls} tokens_in={result.usage.input_tokens} "
                f"tokens_out={result.usage.output_tokens} "
                f"cached={result.usage.cached_share * 100:.0f}% "
                f"cost=${result.cost_usd:.4f}"
            )
        if result.text:
            print(result.text)
        return 0 if result.ok else 1
    finally:
        if hxd is not None:
            await hxd.close()
        if gateway is not None:
            await gateway.aclose()
        if proxy is not None:
            await proxy.close()


def _stderr_worker_event(job_id: str, line: str) -> None:
    print(f"[{job_id}] {line}", file=sys.stderr, flush=True)


def _make_workers(
    args: argparse.Namespace,
    s: Settings,
    binary: str,
    proxy_url: str | None,
    on_event: Callable[[str, str], None] | None,
) -> ParallelWorkers:
    raw_args = vars(args)
    return ParallelWorkers(
        WorkerConfig(
            binary=Path(binary),
            repo=s.workspace,
            backend=s.backend,
            shell=s.shell,
            model=s.model,
            strong_model=s.strong_model,
            max_turns=s.max_turns,
            max_tokens=s.max_tokens,
            max_result_chars=s.max_result_chars,
            max_output=s.max_output,
            verify=s.verify,
            skills=s.skills,
            skills_dirs=tuple(Path(item) for item in s.skills_dirs),
            price_in=s.price_in,
            price_out=s.price_out,
            strong_price_in=s.strong_price_in,
            strong_price_out=s.strong_price_out,
            telemetry=s.telemetry,
            proxy_url=proxy_url,
            max_workers=max(1, int(raw_args.get("workers", 4))),
            model_concurrency=max(1, int(raw_args.get("model_concurrency", 4))),
            base_ref=str(raw_args.get("base_ref") or "HEAD"),
            worktrees_dir=(
                Path(str(raw_args["worktrees_dir"])) if raw_args.get("worktrees_dir") else None
            ),
            keep_worktrees=raw_args.get("keep_worktrees") is True,
            on_event=on_event,
        )
    )


async def _run_parallel(args: argparse.Namespace) -> int:
    rejected = _reject_wsl_workers(args, "parallel")
    if rejected is not None:
        return rejected
    raw_args = vars(args)
    s = settings_from_args(args)
    binary = _maybe_binary(s.hxd)
    if binary is None:
        return 2
    if not s.workspace.is_dir():
        print(f"hx: workspace is not a directory: {s.workspace}", file=sys.stderr)
        return 2
    try:
        rules = [parse_allow_host(item) for item in s.allow_hosts]
    except ValueError as exc:
        print(f"hx: {exc}", file=sys.stderr)
        return 2
    raw_tasks: object = raw_args.get("tasks")
    prompts = (
        [item for item in raw_tasks if isinstance(item, str) and item.strip()]
        if isinstance(raw_tasks, list)
        else []
    )
    if not prompts:
        print("hx: at least one non-empty task is required", file=sys.stderr)
        return 2

    proxy = AllowlistProxy(rules) if rules else None
    proxy_url: str | None = None
    if proxy is not None:
        try:
            proxy_url = await proxy.start()
        except OSError as exc:
            print(f"hx: cannot start network proxy: {exc}", file=sys.stderr)
            return 2

    gateway: OpenAICompatGateway | None = None
    try:
        gateway = OpenAICompatGateway(
            GatewayConfig(
                base_url=s.base_url,
                api_key=s.api_key,
                model=s.model,
                max_tokens=s.max_tokens,
            )
        )
        on_event: Callable[[str, str], None] | None = _stderr_worker_event if not s.quiet else None
        workers = _make_workers(args, s, binary, proxy_url, on_event)
        jobs = [
            WorkerJob(id=f"task-{index}", prompt=prompt)
            for index, prompt in enumerate(prompts, start=1)
        ]
        try:
            outcomes = await workers.run(jobs, gateway)
        except (WorktreeError, ValueError) as exc:
            print(f"hx: {exc}", file=sys.stderr)
            return 2
        for outcome in outcomes:
            if not outcome.ok:
                detail = outcome.error or outcome.text or outcome.reason
                print(
                    f"hx: worker {outcome.id} failed ({outcome.reason}): {detail}",
                    file=sys.stderr,
                )
                continue
            if not s.quiet:
                print(
                    f"[worker {outcome.id}] ok reason={outcome.reason} "
                    f"turns={outcome.result.turns if outcome.result else 0}",
                    file=sys.stderr,
                    flush=True,
                )
            if outcome.text:
                print(outcome.text)
        return 0 if all(outcome.ok for outcome in outcomes) else 1
    finally:
        if gateway is not None:
            await gateway.aclose()
        if proxy is not None:
            await proxy.close()


async def _run_batch(args: argparse.Namespace) -> int:
    rejected = _reject_wsl_workers(args, "batch")
    if rejected is not None:
        return rejected
    raw_args = vars(args)
    s = settings_from_args(args)
    raw_path: object = raw_args.get("tasks_file")
    if not isinstance(raw_path, str) or not raw_path.strip():
        print("hx: a tasks file path is required", file=sys.stderr)
        return 2
    try:
        jobs = load_batch_jobs(Path(raw_path))
    except BatchError as exc:
        print(f"hx: {exc}", file=sys.stderr)
        return 2
    binary = _maybe_binary(s.hxd)
    if binary is None:
        return 2
    if not s.workspace.is_dir():
        print(f"hx: workspace is not a directory: {s.workspace}", file=sys.stderr)
        return 2
    try:
        rules = [parse_allow_host(item) for item in s.allow_hosts]
    except ValueError as exc:
        print(f"hx: {exc}", file=sys.stderr)
        return 2

    proxy = AllowlistProxy(rules) if rules else None
    proxy_url: str | None = None
    if proxy is not None:
        try:
            proxy_url = await proxy.start()
        except OSError as exc:
            print(f"hx: cannot start network proxy: {exc}", file=sys.stderr)
            return 2

    gateway: OpenAICompatGateway | None = None
    try:
        gateway = OpenAICompatGateway(
            GatewayConfig(
                base_url=s.base_url,
                api_key=s.api_key,
                model=s.model,
                max_tokens=s.max_tokens,
            )
        )
        on_event: Callable[[str, str], None] | None = _stderr_worker_event if not s.quiet else None
        workers = _make_workers(args, s, binary, proxy_url, on_event)
        try:
            outcomes = await workers.run(jobs, gateway)
        except (WorktreeError, ValueError) as exc:
            print(f"hx: {exc}", file=sys.stderr)
            return 2
        for outcome in outcomes:
            if not outcome.ok:
                detail = outcome.error or outcome.text or outcome.reason
                print(
                    f"hx: task {outcome.id} failed ({outcome.reason}): {detail}",
                    file=sys.stderr,
                )
        payload = batch_payload(outcomes)
        print(dump_batch_payload(payload))
        return 0 if payload["ok"] is True else 1
    finally:
        if gateway is not None:
            await gateway.aclose()
        if proxy is not None:
            await proxy.close()

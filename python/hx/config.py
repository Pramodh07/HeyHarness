"""Runtime settings: CLI flags with environment-variable fallbacks."""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path

from .broker import parse_git_hosts
from .wsl import (
    WslError,
    resolve_wsl_distro,
    unc_workspace,
    validate_linux_workspace,
)

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"


@dataclass(slots=True)
class Settings:
    workspace: Path
    model: str
    strong_model: str | None
    base_url: str
    api_key: str
    verify: str | None
    max_turns: int
    max_tokens: int | None
    max_result_chars: int
    max_output: int
    backend: str
    shell: str
    hxd: str | None
    # WSL2 only: the Linux workspace path verbatim (also in `workspace` above,
    # which holds the host UNC view for telemetry/skills/broker), and distro.
    linux_workspace: str | None
    wsl_distro: str | None
    price_in: float
    price_out: float
    strong_price_in: float | None
    strong_price_out: float | None
    telemetry: bool
    quiet: bool
    allow_hosts: tuple[str, ...]
    git_hosts: frozenset[str]
    skills: bool
    skills_dirs: tuple[str, ...]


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


def _arg_str(args: argparse.Namespace, name: str) -> str | None:
    value: object = getattr(args, name, None)
    return value if isinstance(value, str) else None


def _arg_int(args: argparse.Namespace, name: str, default: int) -> int:
    value: object = getattr(args, name, None)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _arg_bool(args: argparse.Namespace, name: str) -> bool:
    return getattr(args, name, False) is True


def _arg_list(args: argparse.Namespace, name: str) -> tuple[str, ...]:
    value: object = getattr(args, name, None)
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item.strip())


def settings_from_args(args: argparse.Namespace) -> Settings:
    max_tokens: int | None = _arg_int(args, "max_tokens", 0) or None
    if max_tokens is None:
        env_mt = os.environ.get("HX_MAX_TOKENS", "")
        if env_mt.isdigit():
            max_tokens = int(env_mt)
    raw_workspace = _arg_str(args, "workspace") or "."
    backend = _arg_str(args, "backend") or "auto"
    shell = _arg_str(args, "shell") or "auto"
    hxd = _arg_str(args, "hxd")
    allow_hosts = _arg_list(args, "allow_host")
    linux_workspace: str | None = None
    wsl_distro: str | None = None
    if backend == "wsl":
        # The Linux path must never be resolved through Windows `Path`; host
        # side operations use the UNC view instead.
        wsl_distro = resolve_wsl_distro(_arg_str(args, "wsl_distro"))
        linux_workspace = validate_linux_workspace(raw_workspace)
        if shell not in ("auto", "bash"):
            raise WslError("--shell must be auto or bash with --backend wsl")
        shell = "bash"
        if allow_hosts:
            raise WslError(
                "--allow-host is not supported with --backend wsl: "
                "the v2.0 WSL sandbox has no network"
            )
        # The distro's installed Linux hxd is always used.
        hxd = None
        workspace = Path(unc_workspace(wsl_distro, linux_workspace))
    else:
        workspace = Path(raw_workspace).resolve()
    cli_git_hosts = ",".join(_arg_list(args, "allow_git_host"))
    env_git_hosts = os.environ.get("HX_BROKER_GIT_HOSTS", "")
    git_hosts = parse_git_hosts(f"{env_git_hosts},{cli_git_hosts}")
    model = _arg_str(args, "model") or os.environ.get("HX_MODEL") or DEFAULT_MODEL
    return Settings(
        workspace=workspace,
        model=model,
        strong_model=_arg_str(args, "strong_model") or os.environ.get("HX_STRONG_MODEL") or None,
        base_url=_arg_str(args, "base_url") or os.environ.get("HX_BASE_URL") or DEFAULT_BASE_URL,
        api_key=os.environ.get("HX_API_KEY") or os.environ.get("OPENAI_API_KEY") or "",
        verify=_arg_str(args, "verify"),
        max_turns=_arg_int(args, "max_turns", 30),
        max_tokens=max_tokens,
        max_result_chars=_arg_int(args, "max_result_chars", 24_000),
        max_output=_arg_int(args, "max_output", 24_000),
        backend=backend,
        shell=shell,
        hxd=hxd,
        linux_workspace=linux_workspace,
        wsl_distro=wsl_distro,
        price_in=_env_float("HX_PRICE_IN"),
        price_out=_env_float("HX_PRICE_OUT"),
        strong_price_in=_env_float_opt("HX_STRONG_PRICE_IN"),
        strong_price_out=_env_float_opt("HX_STRONG_PRICE_OUT"),
        telemetry=not _arg_bool(args, "no_telemetry"),
        quiet=_arg_bool(args, "quiet"),
        allow_hosts=allow_hosts,
        git_hosts=git_hosts,
        skills=not _arg_bool(args, "no_skills"),
        skills_dirs=_arg_list(args, "skills_dir"),
    )

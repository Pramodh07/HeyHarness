"""WSL2 backend helpers: validation, path mapping, launch argv and preflight.

The Windows host launches a Linux build of `hxd` inside a dedicated WSL2
distro. Linux paths are never resolved through Windows `Path`; the host only
maps the workspace through the `\\\\wsl.localhost\\<distro>\\...` UNC view for
host-side file work (telemetry and skills). See `docs/wsl2-backend.md`.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from . import __version__

DEFAULT_DISTRO = "hx-sandbox"
WORKSPACE_ROOT = "/home/hx/work"
HXD_BINARY = "/usr/local/libexec/hx/hxd"
HXD_VERSION = f"hxd {__version__}"
DISTRO_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_DISTRO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_HOST_ENV_KEYS = (
    "PATH",
    "SystemRoot",
    "SystemDrive",
    "windir",
    "ComSpec",
    "PATHEXT",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramData",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "TEMP",
    "TMP",
    "TMPDIR",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
)


class WslError(ValueError):
    """A WSL2 configuration or preflight problem; safe to print and exit 2."""


def validate_distro_name(name: str) -> str:
    if not isinstance(name, str) or not _DISTRO_RE.fullmatch(name):
        raise WslError(
            f"invalid WSL distro name {name!r}: expected 1-64 characters matching "
            "[A-Za-z0-9][A-Za-z0-9._-]*"
        )
    return name


def resolve_wsl_distro(explicit: str | None, env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    chosen = explicit or source.get("HX_WSL_DISTRO") or DEFAULT_DISTRO
    return validate_distro_name(chosen)


def validate_linux_workspace(path: str) -> str:
    """Validate a canonical absolute Linux workspace path strictly below
    `/home/hx/work`, returning it verbatim (no Windows path conversion)."""
    if not isinstance(path, str) or not path:
        raise WslError("WSL workspace must be an absolute path under /home/hx/work/")
    if "\x00" in path:
        raise WslError("WSL workspace path contains a NUL byte")
    if not path.startswith("/"):
        raise WslError(
            f"WSL workspace must be an absolute Linux path under /home/hx/work/: {path!r}"
        )
    if path == "/" or path.endswith("/") or "//" in path:
        raise WslError(
            f"WSL workspace must be a canonical path without '//' or a trailing '/': {path!r}"
        )
    parts = path.split("/")[1:]
    if any(part in ("", ".", "..") for part in parts):
        raise WslError(f"WSL workspace must not contain '.' or '..' segments: {path!r}")
    prefix = ["home", "hx", "work"]
    if len(parts) <= len(prefix) or parts[: len(prefix)] != prefix:
        raise WslError(f"WSL workspace must be strictly under {WORKSPACE_ROOT}/: {path!r}")
    return path


def unc_workspace(distro: str, linux_workspace: str) -> str:
    """Host-side UNC view of a Linux workspace (telemetry and skills only)."""
    validate_distro_name(distro)
    validate_linux_workspace(linux_workspace)
    tail = "\\".join(part for part in linux_workspace.split("/") if part)
    return f"\\\\wsl.localhost\\{distro}\\{tail}"


def hxd_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Reduced host environment passed to `hxd.exe`/`wsl.exe` (no secrets,
    no `WSLENV`, no unrelated host variables)."""
    source = os.environ if environ is None else environ
    return {key: source[key] for key in _SAFE_HOST_ENV_KEYS if key in source}


def candidate_wsl_paths(env: Mapping[str, str]) -> list[Path]:
    candidates: list[Path] = []
    system_root = env.get("SystemRoot") or env.get("windir")
    if system_root:
        candidates.append(Path(system_root) / "System32" / "wsl.exe")
    program_files = env.get("ProgramFiles")
    if program_files:
        candidates.append(Path(program_files) / "WSL" / "wsl.exe")
    candidates.append(Path(r"C:\Program Files\WSL\wsl.exe"))
    local = env.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Microsoft" / "WindowsApps" / "wsl.exe")
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def find_wsl_exe(
    env: Mapping[str, str],
    is_file: Callable[[Path], bool] = Path.is_file,
) -> Path:
    candidates = candidate_wsl_paths(env)
    for candidate in candidates:
        if is_file(candidate):
            return candidate
    tried = ", ".join(str(c) for c in candidates) or "(no candidates)"
    raise WslError(f"wsl.exe not found; looked in: {tried}")


def wsl_exe(override: str | os.PathLike[str] | None = None) -> Path:
    if override is not None:
        path = Path(override)
        if not path.is_file():
            raise WslError(f"wsl.exe not found at {path}")
        return path
    if os.name != "nt":
        raise WslError("--backend wsl is only available on Windows hosts")
    return find_wsl_exe(os.environ)


def decode_wsl_output(data: bytes) -> str:
    """Decode `wsl.exe` output, which is UTF-16LE without a BOM on some
    versions and UTF-8 when WSL_UTF8=1 is set."""
    if data.startswith(b"\xff\xfe"):
        return data[2:].decode("utf-16-le", "replace")
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", "replace")
    if b"\x00" in data[: min(len(data), 64)]:
        if len(data) % 2:
            data = data[:-1]
        return data.decode("utf-16-le", "replace")
    return data.decode("utf-8", "replace")


@dataclass(frozen=True, slots=True)
class WslDistro:
    name: str
    state: str
    version: int
    default: bool = False


def parse_wsl_list(text: str) -> list[WslDistro]:
    """Parse `wsl.exe --list --verbose` output into distro rows."""

    def maybe_default(tokens: list[str]) -> tuple[bool, list[str]]:
        if tokens[0] == "*":
            return True, tokens[1:]
        if tokens[0].startswith("*"):
            return True, [tokens[0][1:], *tokens[1:]]
        return False, tokens

    rows: list[WslDistro] = []
    for raw_line in text.lstrip("\ufeff").splitlines():
        tokens = raw_line.strip().split()
        if len(tokens) < 3:
            continue
        default, tokens = maybe_default(tokens)
        if len(tokens) < 3:
            continue
        try:
            version = int(tokens[-1])
        except ValueError:
            continue
        state = tokens[-2]
        name = " ".join(tokens[:-2])
        if not _DISTRO_RE.fullmatch(name):
            continue
        rows.append(
            WslDistro(
                name=name,
                state=state,
                version=version,
                default=default,
            )
        )
    return rows


def _distro_env_args() -> list[str]:
    # /usr/bin/env -i gives the distro process a fixed environment; nothing
    # from Windows (or the WSL launch env) is inherited.
    return [
        "PATH=" + DISTRO_PATH,
        "HOME=/home/hx",
        "LANG=C.UTF-8",
    ]


def distro_exec_argv(wsl_path: str, distro: str, program: str, args: Sequence[str]) -> list[str]:
    validate_distro_name(distro)
    return [
        wsl_path,
        "-d",
        distro,
        "--cd",
        "/",
        "--exec",
        "/usr/bin/env",
        "-i",
        *_distro_env_args(),
        program,
        *args,
    ]


def serve_argv(
    distro: str,
    linux_workspace: str,
    *,
    max_output: int = 24_000,
    timeout_cap_ms: int = 600_000,
    wsl_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Full argv for launching the installed Linux `hxd serve` in the distro."""
    validate_distro_name(distro)
    validate_linux_workspace(linux_workspace)
    exe = str(wsl_exe(wsl_path))
    return distro_exec_argv(
        exe,
        distro,
        HXD_BINARY,
        [
            "serve",
            "--root",
            linux_workspace,
            "--backend",
            "sandbox",
            "--shell",
            "bash",
            "--max-output",
            str(int(max_output)),
            "--timeout-cap",
            str(int(timeout_cap_ms)),
        ],
    )


# --- preflight -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class Runner(Protocol):
    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> CommandResult: ...


def run_command(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> CommandResult:
    try:
        proc = subprocess.run(  # noqa: S603 - argv list, no shell, fixed binary
            list(argv),
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"timed out after {timeout:.0f}s")
    except OSError as exc:
        return CommandResult(127, "", str(exc))
    return CommandResult(
        proc.returncode,
        decode_wsl_output(proc.stdout),
        decode_wsl_output(proc.stderr),
    )


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True, slots=True)
class PreflightReport:
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    def failure_lines(self) -> list[str]:
        return [f"[FAIL] {check.name}: {check.detail}" for check in self.checks if not check.ok]

    def lines(self) -> list[str]:
        return [
            f"[{'ok' if check.ok else 'FAIL'}] {check.name}: {check.detail}"
            for check in self.checks
        ]


def _first_line(text: str, limit: int = 200) -> str:
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return line if len(line) <= limit else line[:limit] + "..."


def _tail(text: str, limit: int = 400) -> str:
    flat = " | ".join(part.strip() for part in text.splitlines() if part.strip())
    return flat[-limit:] if len(flat) > limit else flat


def _check_unc_view(distro: str, linux_workspace: str, *, telemetry: bool, skills: bool) -> Check:
    unc = Path(unc_workspace(distro, linux_workspace))
    try:
        exists = unc.is_dir()
    except OSError as exc:
        return Check("unc view", False, f"cannot access {unc}: {exc}")
    if not exists:
        return Check("unc view", False, f"{unc} is not a readable directory")
    if not os.access(unc, os.R_OK | os.W_OK):
        return Check("unc view", False, f"{unc} is not readable/writable from the host")
    if telemetry:
        telemetry_dir = unc / ".hx"
        try:
            if telemetry_dir.exists() and not os.access(telemetry_dir, os.R_OK | os.W_OK):
                return Check(
                    "unc view", False, f"{telemetry_dir} is not readable/writable from the host"
                )
            if not telemetry_dir.exists() and not os.access(unc, os.W_OK):
                return Check("unc view", False, f"cannot create {telemetry_dir} from the host")
        except OSError as exc:
            return Check("unc view", False, f"cannot access {telemetry_dir}: {exc}")
    if skills:
        skills_dir = unc / ".opencode" / "skills"
        try:
            if skills_dir.exists() and not os.access(skills_dir, os.R_OK):
                return Check("unc view", False, f"{skills_dir} is not readable from the host")
        except OSError as exc:
            return Check("unc view", False, f"cannot access {skills_dir}: {exc}")
    return Check("unc view", True, f"{unc} readable/writable")


def preflight(
    distro: str,
    linux_workspace: str,
    *,
    telemetry: bool = True,
    skills: bool = True,
    runner: Runner = run_command,
    wsl_path: str | os.PathLike[str] | None = None,
    host_version: str = HXD_VERSION,
) -> PreflightReport:
    """Run read-only fail-closed probes before starting the model gateway.

    Validation failures raise `WslError`; every other failure produces a failed
    check so callers can print all results and exit 2.
    """
    validate_distro_name(distro)
    validate_linux_workspace(linux_workspace)
    checks: list[Check] = []

    try:
        exe = wsl_exe(wsl_path)
    except WslError as exc:
        checks.append(Check("wsl.exe", False, str(exc)))
        return PreflightReport(tuple(checks))
    exe_s = str(exe)
    checks.append(Check("wsl.exe", True, exe_s))

    probe_env = hxd_env()
    probe_env["WSL_UTF8"] = "1"

    listed = runner([exe_s, "--list", "--verbose"], probe_env, 30.0)
    if listed.returncode != 0:
        detail = _first_line(listed.stderr) or f"exit {listed.returncode}"
        checks.append(Check("distro", False, f"wsl --list --verbose failed: {detail}"))
    else:
        distros = parse_wsl_list(listed.stdout)
        match = next((d for d in distros if d.name == distro), None)
        if match is None:
            checks.append(Check("distro", False, f"{distro!r} is not a registered WSL distro"))
        elif match.version != 2:
            checks.append(
                Check(
                    "distro",
                    False,
                    f"{distro!r} is WSL version {match.version}; WSL2 is required",
                )
            )
        else:
            checks.append(Check("distro", True, f"{distro} (WSL2, {match.state or 'unknown'})"))

    version_argv = distro_exec_argv(exe_s, distro, HXD_BINARY, ["version"])
    version = runner(version_argv, probe_env, 30.0)
    version_line = _first_line(version.stdout, 120)
    if version.returncode == 0 and version_line == host_version:
        checks.append(Check("hxd version", True, version_line))
    else:
        if version.returncode != 0:
            detail = (
                version_line or _first_line(version.stderr, 120) or f"exit {version.returncode}"
            )
        else:
            detail = f"expected {host_version!r}, got {version_line!r}"
        checks.append(Check("hxd version", False, detail))

    doctor_argv = distro_exec_argv(exe_s, distro, HXD_BINARY, ["doctor", "--root", linux_workspace])
    doctor = runner(doctor_argv, probe_env, 180.0)
    if doctor.returncode == 0:
        checks.append(Check("in-distro preflight", True, "hxd doctor passed"))
    else:
        misses = [line.strip() for line in doctor.stdout.splitlines() if "MISS" in line]
        detail = " ; ".join(misses) if misses else _tail(doctor.stderr or doctor.stdout)
        if not detail:
            detail = f"exit {doctor.returncode}"
        checks.append(Check("in-distro preflight", False, detail[:600]))

    if telemetry or skills:
        checks.append(_check_unc_view(distro, linux_workspace, telemetry=telemetry, skills=skills))
    return PreflightReport(tuple(checks))

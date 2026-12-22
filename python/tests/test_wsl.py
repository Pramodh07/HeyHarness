"""WSL2 backend helpers: validation, path mapping, launch argv and preflight."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import hx.hxd as hxd_module
import pytest
from hx import wsl
from hx.cli import build_parser
from hx.config import settings_from_args
from hx.hxd import HxdClient, RpcError, _hxd_env
from hx.wsl import (
    CommandResult,
    WslError,
    decode_wsl_output,
    distro_exec_argv,
    find_wsl_exe,
    hxd_env,
    parse_wsl_list,
    preflight,
    resolve_wsl_distro,
    serve_argv,
    unc_workspace,
    validate_distro_name,
    validate_linux_workspace,
    wsl_exe,
)

PYTHON_DIR = Path(__file__).resolve().parents[1]


class FakeRunner:
    def __init__(self, handler) -> None:  # type: ignore[no-untyped-def]
        self.handler = handler
        self.calls: list[tuple[list[str], dict[str, str], float]] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> CommandResult:
        self.calls.append((list(argv), dict(env), timeout))
        return self.handler(list(argv))  # type: ignore[no-any-return]


def _make_wsl(tmp_path: Path) -> Path:
    exe = tmp_path / "wsl.exe"
    exe.write_text("", encoding="utf-8")
    return exe


# --- validation and paths ---------------------------------------------------


def test_validate_distro_name_accepts_and_rejects():
    for good in ("hx-sandbox", "Ubuntu", "Ubuntu-22.04", "a", "A.b_c-1"):
        assert validate_distro_name(good) == good
    bad = (
        "",
        " hx",
        "hx sandbox",
        "-leading",
        "a/b",
        "a\\b",
        "..",
        "x" * 65,
        "name\n",
        "emoji-\u2603",
    )
    for value in bad:
        with pytest.raises(WslError):
            validate_distro_name(value)


def test_resolve_wsl_distro_precedence(monkeypatch):
    monkeypatch.delenv("HX_WSL_DISTRO", raising=False)
    assert resolve_wsl_distro(None, {}) == "hx-sandbox"
    assert resolve_wsl_distro("explicit", {"HX_WSL_DISTRO": "from-env"}) == "explicit"
    assert resolve_wsl_distro(None, {"HX_WSL_DISTRO": "from-env"}) == "from-env"
    with pytest.raises(WslError):
        resolve_wsl_distro(None, {"HX_WSL_DISTRO": "bad name"})


def test_validate_linux_workspace_accepts_canonical_paths_verbatim():
    assert validate_linux_workspace("/home/hx/work/repo") == "/home/hx/work/repo"
    assert validate_linux_workspace("/home/hx/work/a/b-c_d") == "/home/hx/work/a/b-c_d"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "relative/path",
        "C:\\Users\\me\\repo",
        "\\\\wsl.localhost\\hx-sandbox\\home\\hx\\work\\repo",
        "/home/hx/work",
        "/home/hx/work/",
        "/home/hx/work//repo",
        "/home/hx/work/../repo",
        "/home/hx/work/./repo",
        "/home/hx/work/repo/",
        "/home/hx/work2/repo",
        "/root/repo",
        "/",
        "/home/hx/work/repo\x00evil",
    ],
)
def test_validate_linux_workspace_rejects_bad_paths(value: str):
    with pytest.raises(WslError):
        validate_linux_workspace(value)


def test_unc_workspace_maps_nested_path():
    assert (
        unc_workspace("hx-sandbox", "/home/hx/work/repo")
        == r"\\wsl.localhost\hx-sandbox\home\hx\work\repo"
    )
    assert (
        unc_workspace("Ubuntu-22.04", "/home/hx/work/team/app")
        == r"\\wsl.localhost\Ubuntu-22.04\home\hx\work\team\app"
    )
    with pytest.raises(WslError):
        unc_workspace("bad name", "/home/hx/work/repo")
    with pytest.raises(WslError):
        unc_workspace("hx-sandbox", "/tmp/repo")


def test_hxd_env_is_reduced_and_excludes_secrets():
    source = {
        "PATH": r"C:\Windows",
        "SystemRoot": r"C:\Windows",
        "WSLENV": "HX_API_KEY",
        "HX_API_KEY": "unit-test-key-not-real",
        "HX_GIT_TOKEN": "unit-test-token-not-real",
        "OPENAI_API_KEY": "unit-test-openai-not-real",
        "HXD_UNRELATED_HOST_VAR": "must-not-pass",
    }
    env = hxd_env(source)
    assert env == {"PATH": r"C:\Windows", "SystemRoot": r"C:\Windows"}
    assert _hxd_env() == hxd_env()
    dumped = "\n".join(f"{k}={v}" for k, v in env.items())
    assert "unit-test" not in dumped
    assert "WSLENV" not in env


# --- wsl.exe lookup and output decoding ------------------------------------


def test_find_wsl_exe_prefers_system32_and_reports_missing():
    env = {
        "SystemRoot": r"C:\Windows",
        "ProgramFiles": r"C:\Program Files",
        "LOCALAPPDATA": r"C:\Users\me\AppData\Local",
    }
    seen: list[Path] = []

    def only_store(path: Path) -> bool:
        seen.append(path)
        return path == Path(r"C:\Program Files\WSL\wsl.exe")

    found = find_wsl_exe(env, is_file=only_store)
    assert found == Path(r"C:\Program Files\WSL\wsl.exe")
    assert seen[0] == Path(r"C:\Windows\System32\wsl.exe")
    assert seen[1] == Path(r"C:\Program Files\WSL\wsl.exe")

    with pytest.raises(WslError) as info:
        find_wsl_exe(env, is_file=lambda _p: False)
    message = str(info.value)
    assert r"C:\Windows\System32\wsl.exe" in message
    assert r"C:\Program Files\WSL\wsl.exe" in message
    assert "WindowsApps" in message


def test_wsl_exe_override_must_exist(tmp_path: Path):
    missing = tmp_path / "missing-wsl.exe"
    with pytest.raises(WslError):
        wsl_exe(missing)
    real = _make_wsl(tmp_path)
    assert wsl_exe(real) == real


def test_decode_wsl_output_handles_boms_and_utf8():
    assert decode_wsl_output(b"\xff\xfe" + "héllo\r\n".encode("utf-16-le")) == "héllo\r\n"
    assert decode_wsl_output(b"\xfe\xff" + "hi".encode("utf-16-be")) == "hi"
    assert decode_wsl_output("WSL2".encode("utf-16-le")) == "WSL2"
    assert decode_wsl_output("plain utf8 é".encode()) == "plain utf8 é"
    assert decode_wsl_output(b"a\x00b") == "a"  # odd length BOM-less UTF-16 is truncated safely


def test_parse_wsl_list_skips_header_and_reads_default_marker():
    text = (
        "\ufeff  NAME            STATE           VERSION\r\n"
        "* hx-sandbox      Running         2\r\n"
        "  docker-desktop  Stopped         2\r\n"
        "  legacy          Running         1\r\n"
        "  bad name        Running         2\r\n"
        "\r\n"
    )
    rows = parse_wsl_list(text)
    assert [(r.name, r.state, r.version, r.default) for r in rows] == [
        ("hx-sandbox", "Running", 2, True),
        ("docker-desktop", "Stopped", 2, False),
        ("legacy", "Running", 1, False),
    ]


def test_parse_wsl_list_ignores_malformed_rows_and_attached_default_marker():
    text = (
        "  NAME STATE VERSION\r\n"
        "*hx-sandbox Running 2\r\n"
        "  \r\n"
        "  broken\r\n"
        "  bad name Running 2\r\n"
        "  hx-sandbox Running two\r\n"
        "  extra columns here Running 2\r\n"
    )
    rows = parse_wsl_list(text)
    assert [(r.name, r.state, r.version, r.default) for r in rows] == [
        ("hx-sandbox", "Running", 2, True)
    ]


# --- launch argv ------------------------------------------------------------


def test_serve_argv_uses_absolute_wsl_env_i_and_installed_binary(tmp_path: Path):
    exe = _make_wsl(tmp_path)
    argv = serve_argv(
        "hx-sandbox",
        "/home/hx/work/my repo",
        max_output=1234,
        timeout_cap_ms=5678,
        wsl_path=exe,
    )
    assert argv == [
        str(exe),
        "-d",
        "hx-sandbox",
        "--cd",
        "/",
        "--exec",
        "/usr/bin/env",
        "-i",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME=/home/hx",
        "LANG=C.UTF-8",
        "/usr/local/libexec/hx/hxd",
        "serve",
        "--root",
        "/home/hx/work/my repo",
        "--backend",
        "sandbox",
        "--shell",
        "bash",
        "--max-output",
        "1234",
        "--timeout-cap",
        "5678",
    ]


def test_distro_exec_argv_and_serve_argv_reject_bad_inputs(tmp_path: Path):
    exe = _make_wsl(tmp_path)
    with pytest.raises(WslError):
        distro_exec_argv(str(exe), "bad name", "/bin/true", [])
    with pytest.raises(WslError):
        serve_argv("hx-sandbox", "/tmp/repo", wsl_path=exe)
    with pytest.raises(WslError):
        serve_argv("bad name", "/home/hx/work/repo", wsl_path=exe)


# --- preflight --------------------------------------------------------------


def test_preflight_success_runs_list_version_and_doctor(tmp_path: Path, monkeypatch):
    exe = _make_wsl(tmp_path)
    listing = ("  NAME        STATE    VERSION\n* hx-sandbox  Running  2\n").encode("utf-16-le")

    def handler(argv: list[str]) -> CommandResult:
        if "--list" in argv:
            return CommandResult(0, listing.decode("utf-16-le"), "")
        if argv[-1] == "version":
            return CommandResult(0, "hxd 0.1.0\n", "")
        if "doctor" in argv:
            return CommandResult(0, "all ok\n", "")
        raise AssertionError(f"unexpected argv: {argv}")

    runner = FakeRunner(handler)
    report = preflight(
        "hx-sandbox",
        "/home/hx/work/repo",
        telemetry=False,
        skills=False,
        runner=runner,
        wsl_path=exe,
        host_version="hxd 0.1.0",
    )
    assert report.ok, report.failure_lines()
    names = [check.name for check in report.checks]
    assert names == ["wsl.exe", "distro", "hxd version", "in-distro preflight"]
    assert len(runner.calls) == 3
    list_argv, list_env, _timeout = runner.calls[0]
    assert list_argv == [str(exe), "--list", "--verbose"]
    assert list_env == {**hxd_env(), "WSL_UTF8": "1"}
    assert "HX_API_KEY" not in list_env
    for argv, env, _timeout in runner.calls[1:]:
        assert argv[:6] == [str(exe), "-d", "hx-sandbox", "--cd", "/", "--exec"]
        assert argv[6:10] == [
            "/usr/bin/env",
            "-i",
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME=/home/hx",
        ]
        assert env == {**hxd_env(), "WSL_UTF8": "1"}
    version_argv = runner.calls[1][0]
    assert version_argv[10:] == ["LANG=C.UTF-8", "/usr/local/libexec/hx/hxd", "version"]
    doctor_argv = runner.calls[2][0]
    assert doctor_argv[10:] == [
        "LANG=C.UTF-8",
        "/usr/local/libexec/hx/hxd",
        "doctor",
        "--root",
        "/home/hx/work/repo",
    ]


def test_preflight_missing_wsl_reports_failure(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(
        wsl, "wsl_exe", lambda _path=None: (_ for _ in ()).throw(WslError("wsl.exe not found"))
    )
    report = preflight(
        "hx-sandbox",
        "/home/hx/work/repo",
        telemetry=False,
        skills=False,
    )
    assert not report.ok
    assert [c.name for c in report.checks] == ["wsl.exe"]
    assert any("wsl.exe not found" in line for line in report.failure_lines())


def test_preflight_reports_missing_wrong_version_and_v1_distro(tmp_path: Path):
    exe = _make_wsl(tmp_path)

    def make_handler(list_text: str, version: str = "hxd 0.1.0", rc: int = 0):
        def handler(argv: list[str]) -> CommandResult:
            if "--list" in argv:
                return CommandResult(0, list_text, "")
            if argv[-1] == "version":
                return CommandResult(0, version, "")
            if "doctor" in argv:
                return CommandResult(rc, "hxd doctor\n", "")
            raise AssertionError(argv)

        return handler

    missing = preflight(
        "hx-sandbox",
        "/home/hx/work/repo",
        telemetry=False,
        skills=False,
        runner=FakeRunner(make_handler("  NAME     STATE    VERSION\n  Ubuntu   Running  2\n")),
        wsl_path=exe,
    )
    assert not missing.ok
    failed = dict((c.name, c.detail) for c in missing.checks if not c.ok)
    assert set(failed) == {"distro"}

    v1 = preflight(
        "hx-sandbox",
        "/home/hx/work/repo",
        telemetry=False,
        skills=False,
        runner=FakeRunner(
            make_handler("  NAME        STATE    VERSION\n  hx-sandbox  Stopped  1\n")
        ),
        wsl_path=exe,
    )
    assert not v1.ok
    v1_failed = dict((c.name, c.detail) for c in v1.checks if not c.ok)
    assert "WSL2 is required" in v1_failed["distro"]

    mismatch = preflight(
        "hx-sandbox",
        "/home/hx/work/repo",
        telemetry=False,
        skills=False,
        runner=FakeRunner(
            make_handler(
                "  NAME        STATE    VERSION\n* hx-sandbox  Running  2\n", version="hxd 9.9.9\n"
            )
        ),
        wsl_path=exe,
        host_version="hxd 0.1.0",
    )
    assert not mismatch.ok
    details = "\n".join(mismatch.failure_lines())
    assert "hxd version" in details
    assert "hxd 0.1.0" in details and "hxd 9.9.9" in details


def test_preflight_doctor_failure_includes_miss_lines(tmp_path: Path):
    exe = _make_wsl(tmp_path)

    def handler(argv: list[str]) -> CommandResult:
        if "--list" in argv:
            return CommandResult(
                0, "  NAME        STATE    VERSION\n  hx-sandbox  Running  2\n", ""
            )
        if argv[-1] == "version":
            return CommandResult(0, "hxd 0.1.0\n", "")
        if "doctor" in argv:
            return CommandResult(
                1,
                "uid:               ok  1000\n"
                "no windows drives: MISS unexpected Windows drive mount(s): /mnt/c\n",
                "",
            )
        raise AssertionError(argv)

    report = preflight(
        "hx-sandbox",
        "/home/hx/work/repo",
        telemetry=False,
        skills=False,
        runner=FakeRunner(handler),
        wsl_path=exe,
    )
    assert not report.ok
    check = next(c for c in report.checks if c.name == "in-distro preflight")
    assert "MISS" in check.detail
    assert "/mnt/c" in check.detail


def test_preflight_includes_unc_check_when_host_needs_it(tmp_path: Path, monkeypatch):
    exe = _make_wsl(tmp_path)

    def handler(argv: list[str]) -> CommandResult:
        if "--list" in argv:
            return CommandResult(
                0, "  NAME        STATE    VERSION\n  hx-sandbox  Running  2\n", ""
            )
        if argv[-1] == "version":
            return CommandResult(0, "hxd 0.1.0\n", "")
        return CommandResult(0, "ok\n", "")

    monkeypatch.setattr(
        wsl,
        "_check_unc_view",
        lambda distro, ws, *, telemetry, skills: wsl.Check("unc view", True, "fake readable"),
    )
    report = preflight(
        "hx-sandbox",
        "/home/hx/work/repo",
        telemetry=True,
        skills=True,
        runner=FakeRunner(handler),
        wsl_path=exe,
    )
    assert report.ok
    assert report.checks[-1].name == "unc view"


def test_preflight_malformed_or_failed_list_output_fails_closed(tmp_path: Path):
    exe = _make_wsl(tmp_path)

    def make_runner(list_result: CommandResult) -> FakeRunner:
        def handler(argv: list[str]) -> CommandResult:
            if "--list" in argv:
                return list_result
            if argv[-1] == "version":
                return CommandResult(0, "hxd 0.1.0\n", "")
            if "doctor" in argv:
                return CommandResult(0, "all ok\n", "")
            raise AssertionError(f"unexpected argv: {argv}")

        return FakeRunner(handler)

    for list_result in (
        CommandResult(0, "garbage without columns\n", ""),
        CommandResult(0, "", ""),
        CommandResult(1, "", "WSL_E_DEFAULT_DISTRO_NOT_FOUND: failed to enumerate\n"),
    ):
        report = preflight(
            "hx-sandbox",
            "/home/hx/work/repo",
            telemetry=False,
            skills=False,
            runner=make_runner(list_result),
            wsl_path=exe,
            host_version="hxd 0.1.0",
        )
        assert not report.ok
        failed = {check.name: check.detail for check in report.checks if not check.ok}
        assert set(failed) == {"distro"}
        if list_result.returncode:
            assert "wsl --list --verbose failed" in failed["distro"]
            assert "WSL_E_DEFAULT_DISTRO_NOT_FOUND" in failed["distro"]
        else:
            assert "not a registered WSL distro" in failed["distro"]


def test_run_command_decodes_utf16_output_without_bom():
    code = (
        "import sys; "
        "sys.stdout.buffer.write('ok\\n'.encode('utf-16-le')); "
        "sys.stderr.buffer.write('bad\\n'.encode('utf-16-le'))"
    )
    result = wsl.run_command([sys.executable, "-c", code], {}, 10.0)
    assert result.returncode == 0
    assert result.stdout.strip() == "ok"
    assert result.stderr.strip() == "bad"


def test_check_unc_view_failure_and_success_paths(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(wsl, "unc_workspace", lambda _distro, _linux: str(ws))

    # Base directory missing.
    monkeypatch.setattr(wsl, "unc_workspace", lambda _distro, _linux: str(tmp_path / "nope"))
    check = wsl._check_unc_view("hx-sandbox", "/home/hx/work/repo", telemetry=True, skills=True)
    assert not check.ok
    assert "not a readable directory" in check.detail

    monkeypatch.setattr(wsl, "unc_workspace", lambda _distro, _linux: str(ws))

    # Base exists but is not writable from the host.
    monkeypatch.setattr(wsl.os, "access", lambda _p, _m: False)
    check = wsl._check_unc_view("hx-sandbox", "/home/hx/work/repo", telemetry=True, skills=False)
    assert not check.ok
    assert "not readable/writable from the host" in check.detail

    # Telemetry directory exists but is not accessible.
    hx_dir = ws / ".hx"
    hx_dir.mkdir()
    monkeypatch.setattr(wsl.os, "access", lambda p, _m: Path(p) != hx_dir)
    check = wsl._check_unc_view("hx-sandbox", "/home/hx/work/repo", telemetry=True, skills=False)
    assert not check.ok
    assert ".hx" in check.detail
    assert "not readable/writable from the host" in check.detail

    # Skills directory exists but is not readable.
    skills_dir = ws / ".opencode" / "skills"
    skills_dir.mkdir(parents=True)
    monkeypatch.setattr(wsl.os, "access", lambda p, _m: Path(p) != skills_dir)
    check = wsl._check_unc_view("hx-sandbox", "/home/hx/work/repo", telemetry=False, skills=True)
    assert not check.ok
    assert "skills" in check.detail
    assert "not readable from the host" in check.detail

    # Telemetry check skipped when disabled; accessible layout passes.
    monkeypatch.setattr(wsl.os, "access", lambda _p, _m: True)
    check = wsl._check_unc_view("hx-sandbox", "/home/hx/work/repo", telemetry=True, skills=True)
    assert check.ok


def test_preflight_validates_arguments_before_running():
    with pytest.raises(WslError):
        preflight(
            "bad name", "/home/hx/work/repo", runner=FakeRunner(lambda _a: CommandResult(0, "", ""))
        )
    with pytest.raises(WslError):
        preflight("hx-sandbox", "/tmp/repo", runner=FakeRunner(lambda _a: CommandResult(0, "", "")))


def test_run_command_maps_timeout_and_oserror(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="wsl.exe", timeout=1)

    monkeypatch.setattr(wsl.subprocess, "run", timeout)
    result = wsl.run_command(["wsl.exe"], {}, 1.0)
    assert result.returncode == 124
    assert "timed out" in result.stderr

    def oserror(*_args, **_kwargs):
        raise OSError("boom")

    monkeypatch.setattr(wsl.subprocess, "run", oserror)
    result = wsl.run_command(["wsl.exe"], {}, 1.0)
    assert result.returncode == 127
    assert "boom" in result.stderr


# --- config / settings ------------------------------------------------------


def test_settings_wsl_preserves_linux_workspace_and_maps_unc(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HX_WSL_DISTRO", raising=False)
    monkeypatch.setenv("HX_HXD", str(tmp_path / "host-hxd.exe"))
    args = build_parser().parse_args(
        [
            "run",
            "task",
            "--backend",
            "wsl",
            "--workspace",
            "/home/hx/work/my-repo",
            "--hxd",
            str(tmp_path / "ignored.exe"),
        ]
    )
    settings = settings_from_args(args)
    assert settings.backend == "wsl"
    assert settings.linux_workspace == "/home/hx/work/my-repo"
    assert settings.wsl_distro == "hx-sandbox"
    assert settings.workspace == Path(r"\\wsl.localhost\hx-sandbox\home\hx\work\my-repo")
    assert settings.hxd is None
    assert settings.shell == "bash"


def test_settings_wsl_distro_flag_and_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HX_WSL_DISTRO", "from-env")
    args = build_parser().parse_args(
        ["run", "task", "--backend", "wsl", "--workspace", "/home/hx/work/repo"]
    )
    assert settings_from_args(args).wsl_distro == "from-env"
    args = build_parser().parse_args(
        [
            "run",
            "task",
            "--backend",
            "wsl",
            "--workspace",
            "/home/hx/work/repo",
            "--wsl-distro",
            "explicit",
        ]
    )
    assert settings_from_args(args).wsl_distro == "explicit"


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["--workspace", "relative/repo"], "absolute Linux path"),
        (["--workspace", "/home/hx/work"], "strictly under"),
        (["--workspace", "/home/hx/work/../etc"], "'.' or '..'"),
        (["--workspace", "/home/hx/work/repo", "--shell", "cmd"], "--shell must be auto or bash"),
        (
            ["--workspace", "/home/hx/work/repo", "--allow-host", "example.com:443"],
            "--allow-host is not supported",
        ),
        (
            ["--workspace", "/home/hx/work/repo", "--wsl-distro", "bad name"],
            "invalid WSL distro name",
        ),
    ],
)
def test_settings_wsl_rejections(monkeypatch, argv: list[str], expected: str):
    monkeypatch.delenv("HX_WSL_DISTRO", raising=False)
    args = build_parser().parse_args(["run", "task", "--backend", "wsl", *argv])
    with pytest.raises(WslError) as info:
        settings_from_args(args)
    assert expected in str(info.value)


def test_settings_non_wsl_unchanged(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HX_WSL_DISTRO", raising=False)
    args = build_parser().parse_args(["run", "task", "--workspace", str(tmp_path)])
    settings = settings_from_args(args)
    assert settings.backend == "auto"
    assert settings.linux_workspace is None
    assert settings.wsl_distro is None
    assert settings.workspace == tmp_path.resolve()
    assert settings.shell == "auto"


# --- HxdClient validation ---------------------------------------------------


def test_hxd_start_wsl_requires_distro_and_rejects_proxy(tmp_path: Path):
    async def scenario() -> None:
        with pytest.raises(RpcError) as info:
            await HxdClient.start(None, "/home/hx/work/repo", backend="wsl")
        assert "requires a distro" in info.value.message
        with pytest.raises(RpcError) as info:
            await HxdClient.start(
                None,
                "/home/hx/work/repo",
                backend="wsl",
                wsl_distro="hx-sandbox",
                proxy_url="http://127.0.0.1:1",
            )
        assert "proxy" in info.value.message

    asyncio.run(scenario())


_FAKE_WSL_HXD = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

INFO = {"root": "/home/hx/work/repo", "backend": "linux-bwrap", "shell": "bash",
        "max_output_bytes": 1234, "started_ms": 1}
send({"jsonrpc": "2.0", "method": "ready", "params": INFO})
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    method = req.get("method")
    if method == "shutdown":
        send({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}})
        break
    if method == "ping":
        send({"jsonrpc": "2.0", "id": req["id"], "result": {"pong": True}})
    elif method == "info":
        send({"jsonrpc": "2.0", "id": req["id"], "result": INFO})
    else:
        send({"jsonrpc": "2.0", "id": req["id"],
              "error": {"code": -32601, "message": "unknown method"}})
"""

_FAKE_EOF_HXD = r"""
import json, sys

sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "ready",
    "params": {"backend": "linux-bwrap", "shell": "bash", "root": "/home/hx/work/repo"}}) + "\n")
sys.stdout.flush()
for line in sys.stdin:
    req = json.loads(line)
    if req.get("method") == "ping":
        sys.exit(3)
"""


def test_hxd_start_wsl_rejects_invalid_distro_and_workspace():
    async def scenario() -> None:
        with pytest.raises(RpcError) as info:
            await HxdClient.start(None, "/tmp/repo", backend="wsl", wsl_distro="hx-sandbox")
        assert "strictly under" in info.value.message
        with pytest.raises(RpcError) as info:
            await HxdClient.start(None, "/home/hx/work/repo", backend="wsl", wsl_distro="bad name")
        assert "invalid WSL distro name" in info.value.message

    asyncio.run(scenario())


def test_wsl_hxd_client_ready_ping_shutdown_with_fake_child(monkeypatch):
    seen: dict[str, object] = {}

    def fake_serve_argv(distro: str, workspace: str, **kwargs: object) -> list[str]:
        seen["args"] = (distro, workspace, kwargs)
        return [sys.executable, "-c", _FAKE_WSL_HXD]

    monkeypatch.setattr(hxd_module, "serve_argv", fake_serve_argv)

    async def scenario() -> None:
        client = await HxdClient.start(
            None,
            "/home/hx/work/repo",
            backend="wsl",
            wsl_distro="hx-sandbox",
            max_output=1234,
            timeout_cap_ms=5678,
        )
        try:
            assert client.info.backend == "linux-bwrap"
            assert client.info.shell == "bash"
            assert await client.call("ping", {}) == {"pong": True}
            info = await client.call("info", {})
            assert info["root"] == "/home/hx/work/repo"
            with pytest.raises(RpcError) as exc:
                await client.call("nope", {})
            assert exc.value.code == -32601
        finally:
            await client.close()

    asyncio.run(scenario())
    assert seen["args"] == (
        "hx-sandbox",
        "/home/hx/work/repo",
        {"max_output": 1234, "timeout_cap_ms": 5678},
    )


def test_wsl_hxd_client_child_exit_before_ready_is_an_error(monkeypatch):
    code = "import sys; sys.stderr.write('startup failed\\n'); sys.exit(7)"
    monkeypatch.setattr(hxd_module, "serve_argv", lambda *_a, **_k: [sys.executable, "-c", code])

    async def scenario() -> str:
        with pytest.raises(RpcError) as info:
            await HxdClient.start(
                None,
                "/home/hx/work/repo",
                backend="wsl",
                wsl_distro="hx-sandbox",
                ready_timeout=10.0,
            )
        return info.value.message

    message = asyncio.run(scenario())
    assert "hxd exited (code 7)" in message


def test_wsl_hxd_client_reports_eof_while_a_call_is_pending(monkeypatch):
    monkeypatch.setattr(
        hxd_module, "serve_argv", lambda *_a, **_k: [sys.executable, "-c", _FAKE_EOF_HXD]
    )

    async def scenario() -> str:
        client = await HxdClient.start(
            None, "/home/hx/work/repo", backend="wsl", wsl_distro="hx-sandbox"
        )
        try:
            with pytest.raises(RpcError) as info:
                await client.call("ping", {})
            return info.value.message
        finally:
            await client.close()

    message = asyncio.run(scenario())
    assert "hxd exited (code 3)" in message


# --- CLI rejection smoke tests (no provisioned distro needed) ---------------


def _cli_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PYTHON_DIR)
    return env


def _run_cli(tmp_path: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hx", *argv],
        capture_output=True,
        text=True,
        env=_cli_env(),
        cwd=str(tmp_path),
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    "argv, expected",
    [
        (
            [
                "run",
                "task",
                "--backend",
                "wsl",
                "--workspace",
                "/home/hx/work/repo",
                "--allow-host",
                "example.com:443",
            ],
            "--allow-host is not supported",
        ),
        (
            [
                "run",
                "task",
                "--backend",
                "wsl",
                "--workspace",
                "/home/hx/work/repo",
                "--shell",
                "cmd",
            ],
            "--shell must be auto or bash",
        ),
        (
            ["run", "task", "--backend", "wsl", "--workspace", "C:\\repo"],
            "absolute Linux path",
        ),
        (
            [
                "run",
                "task",
                "--backend",
                "wsl",
                "--workspace",
                "/home/hx/work/repo",
                "--wsl-distro",
                "bad name",
            ],
            "invalid WSL distro name",
        ),
        (
            [
                "parallel",
                "one",
                "--backend",
                "wsl",
                "--workspace",
                "/home/hx/work/repo",
            ],
            "not supported for `hx parallel`",
        ),
        (
            [
                "batch",
                "tasks.json",
                "--backend",
                "wsl",
                "--workspace",
                "/home/hx/work/repo",
            ],
            "not supported for `hx batch`",
        ),
        (
            ["doctor", "--wsl", "--workspace", "C:\\repo"],
            "absolute Linux path",
        ),
        (
            [
                "doctor",
                "--wsl",
                "--workspace",
                "/home/hx/work/repo",
                "--distro",
                "bad/name",
            ],
            "invalid WSL distro name",
        ),
    ],
)
def test_cli_rejects_invalid_wsl_requests_before_spawning(
    tmp_path: Path, argv: list[str], expected: str
):
    proc = _run_cli(tmp_path, argv)
    assert proc.returncode == 2, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert expected in proc.stderr
    assert "Traceback" not in proc.stderr

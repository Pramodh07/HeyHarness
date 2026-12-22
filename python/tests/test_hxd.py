"""Tests for the hxd subprocess environment reduction."""

from __future__ import annotations

from hx.hxd import _hxd_env


def test_hxd_child_env_excludes_secrets_and_unrelated_variables(monkeypatch):
    monkeypatch.setenv("HX_API_KEY", "unit-test-api-key-not-real")
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-openai-key-not-real")
    monkeypatch.setenv("HX_GIT_TOKEN", "unit-test-git-token-not-real")
    monkeypatch.setenv("HXD_UNRELATED_HOST_VAR", "must-not-pass")

    env = _hxd_env()

    dumped = "\n".join(f"{key}={value}" for key, value in env.items())
    for forbidden in (
        "HX_API_KEY",
        "OPENAI_API_KEY",
        "HX_GIT_TOKEN",
        "HXD_UNRELATED_HOST_VAR",
        "unit-test-",
    ):
        assert forbidden not in dumped
    assert all(
        key
        in {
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
        }
        for key in env
    )

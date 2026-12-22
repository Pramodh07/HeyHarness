"""Config tests: env fallbacks for routing models and per-model prices."""

from __future__ import annotations

from pathlib import Path

from hx.cli import build_parser
from hx.config import settings_from_args


def _clear_env(monkeypatch) -> None:
    for key in (
        "HX_MODEL",
        "HX_STRONG_MODEL",
        "HX_PRICE_IN",
        "HX_PRICE_OUT",
        "HX_STRONG_PRICE_IN",
        "HX_STRONG_PRICE_OUT",
    ):
        monkeypatch.delenv(key, raising=False)


def test_strong_price_is_none_when_unset_so_primary_price_applies(tmp_path: Path, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("HX_PRICE_IN", "1.5")
    args = build_parser().parse_args(["run", "task", "--workspace", str(tmp_path)])
    settings = settings_from_args(args)
    assert settings.price_in == 1.5
    assert settings.strong_price_in is None
    assert settings.strong_price_out is None
    assert settings.strong_model is None


def test_explicit_zero_strong_price_is_preserved(tmp_path: Path, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("HX_PRICE_IN", "1.5")
    monkeypatch.setenv("HX_STRONG_PRICE_IN", "0")
    monkeypatch.setenv("HX_STRONG_PRICE_OUT", "0")
    monkeypatch.setenv("HX_STRONG_MODEL", "strong")
    args = build_parser().parse_args(["run", "task", "--workspace", str(tmp_path)])
    settings = settings_from_args(args)
    assert settings.strong_model == "strong"
    assert settings.strong_price_in == 0.0
    assert settings.strong_price_out == 0.0


def test_parallel_parser_defaults_and_flags(tmp_path: Path):
    parser = build_parser()
    defaults = parser.parse_args(["parallel", "one", "two", "--workspace", str(tmp_path)])
    assert defaults.workers == 4
    assert defaults.model_concurrency == 4
    assert defaults.base_ref == "HEAD"
    assert defaults.keep_worktrees is False
    assert defaults.tasks == ["one", "two"]

    custom = parser.parse_args(
        [
            "parallel",
            "one",
            "--workers",
            "2",
            "--model-concurrency",
            "1",
            "--base-ref",
            "main",
            "--worktrees-dir",
            str(tmp_path / "wt"),
            "--keep-worktrees",
            "--strong-model",
            "strong",
            "--model",
            "cheap",
        ]
    )
    assert custom.workers == 2
    assert custom.model_concurrency == 1
    assert custom.base_ref == "main"
    assert custom.worktrees_dir == str(tmp_path / "wt")
    assert custom.keep_worktrees is True
    assert custom.strong_model == "strong"
    assert custom.model == "cheap"


def test_batch_parser_defaults_and_flags(tmp_path: Path, monkeypatch):
    _clear_env(monkeypatch)
    parser = build_parser()
    defaults = parser.parse_args(["batch", "tasks.json", "--workspace", str(tmp_path)])
    assert defaults.tasks_file == "tasks.json"
    assert defaults.workers == 4
    assert defaults.model_concurrency == 4
    assert defaults.base_ref == "HEAD"
    assert defaults.keep_worktrees is False

    custom = parser.parse_args(
        [
            "batch",
            "tasks.json",
            "--workers",
            "3",
            "--model-concurrency",
            "2",
            "--base-ref",
            "main",
            "--worktrees-dir",
            str(tmp_path / "wt"),
            "--keep-worktrees",
        ]
    )
    assert custom.workers == 3
    assert custom.model_concurrency == 2
    assert custom.base_ref == "main"
    assert custom.worktrees_dir == str(tmp_path / "wt")
    assert custom.keep_worktrees is True


def test_run_parser_tui_flag_defaults_off(tmp_path: Path, monkeypatch):
    _clear_env(monkeypatch)
    parser = build_parser()
    plain = parser.parse_args(["run", "task", "--workspace", str(tmp_path)])
    assert plain.tui is False
    tui = parser.parse_args(["run", "task", "--workspace", str(tmp_path), "--tui"])
    assert tui.tui is True

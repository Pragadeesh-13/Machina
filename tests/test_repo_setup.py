"""Tests for zero-command repository config bootstrap (AC-01, AC-02)."""

from __future__ import annotations

from pathlib import Path

from machina.config import config_path, load_config
from machina.repo_setup import RepoConfigResult, ensure_repo_config


def test_ensure_repo_config_creates_python_config(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

    result = ensure_repo_config(tmp_path)

    assert isinstance(result, RepoConfigResult)
    assert result.created is True
    assert result.path == config_path(tmp_path)
    assert config_path(tmp_path).exists()
    assert result.config.docker.image == "python:3.12-slim"
    assert result.config.gates.test == "pytest"
    assert result.config.gates.holdout == "pytest /holdouts"
    assert load_config(tmp_path) == result.config


def test_ensure_repo_config_creates_node_config(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"name": "demo"}', encoding="utf-8")

    result = ensure_repo_config(tmp_path)

    assert result.created is True
    assert config_path(tmp_path).exists()
    assert result.config.docker.image == "node:20-slim"
    assert result.config.gates.test == "npm test"


def test_ensure_repo_config_creates_generic_config(tmp_path: Path) -> None:
    result = ensure_repo_config(tmp_path)

    assert result.created is True
    assert config_path(tmp_path).exists()
    assert result.config.docker.image == "ubuntu:24.04"


def test_ensure_repo_config_preserves_existing_bytes_and_custom_values(tmp_path: Path) -> None:
    config = config_path(tmp_path)
    config.parent.mkdir(parents=True, exist_ok=True)
    original = (
        "version: 1\n"
        "gates:\n"
        "  test: custom-test\n"
        "  holdout: custom-holdout\n"
        "defaults:\n"
        "  t3_provider: opencode\n"
        "  t3_model: opencode-go/custom\n"
    )
    config.write_text(original, encoding="utf-8")
    before = config.read_bytes()

    result = ensure_repo_config(tmp_path)

    assert result.created is False
    assert result.path == config
    assert config.read_bytes() == before
    assert result.config.defaults.t3_provider == "opencode"
    assert result.config.defaults.t3_model == "opencode-go/custom"
    assert result.config.gates.test == "custom-test"
    assert result.config.gates.holdout == "custom-holdout"

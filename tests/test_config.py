"""Tests for `.machina/config.yaml` detection, loading, and saving."""

from pathlib import Path

import pytest

from machina.config import detect_repo_config, load_config, save_config


def test_detect_python_repo(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.docker.image == "python:3.12-slim"
    assert cfg.gates.test == "pytest"
    assert cfg.gates.holdout == "pytest /holdouts"
    assert cfg.docker.network == "none"


def test_detect_node_repo(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"name": "demo"}', encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.docker.image == "node:20-slim"
    assert cfg.gates.test == "npm test"


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    saved = save_config(tmp_path, cfg)
    assert saved == tmp_path / ".machina" / "config.yaml"

    loaded = load_config(tmp_path)
    assert loaded == cfg


def test_load_missing_config_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="machina init"):
        load_config(tmp_path)

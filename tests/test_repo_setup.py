"""Tests for zero-command repository config bootstrap (AC-01 through AC-06)."""

from __future__ import annotations

from pathlib import Path

from machina.config import config_path, load_config, save_config
from machina.repo_setup import (
    RepoConfigResult,
    ensure_repo_config,
    ensure_t3_selection,
)
from machina.t3_catalog import T3ModelOption, T3ProviderOption


def _catalog() -> list[T3ProviderOption]:
    return [
        T3ProviderOption(
            instance_id="antigravity",
            driver="antigravity",
            display_name="Antigravity",
            models=(
                T3ModelOption(slug="gemini-4-neon", label="Gemini 4 Neon"),
                T3ModelOption(slug="gemini-4-pro", label="Gemini 4 Pro"),
            ),
        ),
        T3ProviderOption(
            instance_id="opencode",
            driver="opencode",
            display_name="OpenCode",
            models=(
                T3ModelOption(slug="opencode-go/other", label="Other"),
                T3ModelOption(slug="opencode-go/custom", label="Custom"),
            ),
        ),
    ]


def _write_config(
    repo: Path,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> Path:
    (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = ensure_repo_config(repo).config
    cfg.defaults.t3_provider = provider
    cfg.defaults.t3_model = model
    save_config(repo, cfg)
    return config_path(repo)


def test_ensure_repo_config_creates_python_config(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

    result = ensure_repo_config(tmp_path)

    assert isinstance(result, RepoConfigResult)
    assert result.created is True
    assert result.path == config_path(tmp_path)
    assert config_path(tmp_path).exists()
    assert result.config.docker.image == "machina-dev:latest"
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


def test_ensure_t3_selection_auto_selects_first_provider_and_model(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

    provider, model = ensure_t3_selection(tmp_path, _catalog(), env={})

    assert (provider, model) == ("antigravity", "gemini-4-neon")
    saved = load_config(tmp_path)
    assert saved.defaults.t3_provider == "antigravity"
    assert saved.defaults.t3_model == "gemini-4-neon"


def test_ensure_t3_selection_keeps_explicit_config_unchanged(tmp_path: Path) -> None:
    config = _write_config(tmp_path, provider="opencode", model="opencode-go/other")
    before = config.read_bytes()

    provider, model = ensure_t3_selection(tmp_path, _catalog(), env={})

    assert (provider, model) == ("opencode", "opencode-go/other")
    assert config.read_bytes() == before


def test_ensure_t3_selection_env_wins_without_persisting(tmp_path: Path) -> None:
    config = _write_config(tmp_path, provider="opencode", model="opencode-go/other")
    before = config.read_bytes()
    env = {
        "MACHINA_T3_PROVIDER": "antigravity",
        "MACHINA_T3_MODEL": "gemini-4-pro",
    }

    provider, model = ensure_t3_selection(tmp_path, _catalog(), env=env)

    assert (provider, model) == ("antigravity", "gemini-4-pro")
    assert config.read_bytes() == before
    saved = load_config(tmp_path)
    assert saved.defaults.t3_provider == "opencode"
    assert saved.defaults.t3_model == "opencode-go/other"


def test_ensure_t3_selection_fills_model_for_provider_only(tmp_path: Path) -> None:
    config = _write_config(tmp_path, provider="antigravity", model=None)

    provider, model = ensure_t3_selection(tmp_path, _catalog(), env={})

    assert (provider, model) == ("antigravity", "gemini-4-neon")
    saved = load_config(tmp_path)
    assert saved.defaults.t3_provider == "antigravity"
    assert saved.defaults.t3_model == "gemini-4-neon"
    assert config.exists()


def test_ensure_t3_selection_fills_provider_for_model_only(tmp_path: Path) -> None:
    _write_config(tmp_path, provider=None, model="opencode-go/other")

    provider, model = ensure_t3_selection(tmp_path, _catalog(), env={})

    assert (provider, model) == ("opencode", "opencode-go/other")
    saved = load_config(tmp_path)
    assert saved.defaults.t3_provider == "opencode"
    assert saved.defaults.t3_model == "opencode-go/other"


def test_ensure_t3_selection_empty_catalog_returns_blank_without_raising(
    tmp_path: Path,
) -> None:
    _write_config(tmp_path)

    provider, model = ensure_t3_selection(tmp_path, [], env={})

    assert (provider, model) == ("", "")

"""Zero-command repository bootstrap helpers for the Machina TUI."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from machina.config import (
    MachinaConfig,
    config_path,
    detect_repo_config,
    load_config,
    save_config,
)
from machina.t3_catalog import T3ProviderOption


@dataclass(frozen=True)
class RepoConfigResult:
    """Result of ensuring `.machina/config.yaml` exists for a repository."""

    config: MachinaConfig
    path: Path
    created: bool


def ensure_machina_git_excluded(repo_path: Path) -> bool:
    """Ensure `.machina/` is ignored locally via `.git/info/exclude` without touching `.gitignore`."""
    resolved = repo_path.resolve()
    git_dir = resolved / ".git"
    if git_dir.is_file():
        # Linked worktree: resolve actual gitdir
        try:
            text = git_dir.read_text(encoding="utf-8", errors="ignore").strip()
            if text.lower().startswith("gitdir:"):
                raw = text.split(":", 1)[1].strip()
                git_dir = (resolved / raw).resolve()
        except OSError:
            return False
    if not git_dir.is_dir():
        return False
    exclude_path = git_dir / "info" / "exclude"
    try:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_path.read_text(encoding="utf-8", errors="ignore") if exclude_path.exists() else ""
        lines = [line.strip() for line in existing.splitlines()]
        if ".machina/" in lines or ".machina" in lines:
            return False
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with exclude_path.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}# Machina local runtime state\n.machina/\n")
        return True
    except OSError:
        return False


def ensure_repo_config(repo_path: Path) -> RepoConfigResult:
    """Ensure `.machina/config.yaml` exists and `.machina/` is excluded from git status."""
    ensure_machina_git_excluded(repo_path)
    path = config_path(repo_path)
    if path.exists():
        return RepoConfigResult(config=load_config(repo_path), path=path, created=False)
    config = detect_repo_config(repo_path)
    saved_path = save_config(repo_path, config)
    return RepoConfigResult(config=config, path=saved_path, created=True)


def _non_blank(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def _first_model_for_provider(
    catalog: Sequence[T3ProviderOption], provider: str
) -> str:
    for option in catalog:
        if option.instance_id == provider:
            return _non_blank(option.models[0].slug) if option.models else ""
    for option in catalog:
        if option.driver == provider:
            return _non_blank(option.models[0].slug) if option.models else ""
    return ""


def _provider_for_model(catalog: Sequence[T3ProviderOption], model: str) -> str:
    for option in catalog:
        for model_option in option.models:
            if _non_blank(model_option.slug) == model:
                return _non_blank(option.instance_id)
    return ""


def ensure_t3_selection(
    repo_path: Path,
    catalog: Sequence[T3ProviderOption],
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return (provider, model), auto-selecting from the catalog when unset."""
    result = ensure_repo_config(repo_path)
    config = result.config
    environment = os.environ if env is None else env

    env_provider = _non_blank(environment.get("MACHINA_T3_PROVIDER"))
    env_model = _non_blank(environment.get("MACHINA_T3_MODEL"))
    config_provider = _non_blank(config.defaults.t3_provider)
    config_model = _non_blank(config.defaults.t3_model)

    provider = env_provider or config_provider
    model = env_model or config_model

    auto_provider = ""
    auto_model = ""

    if not provider and not model:
        for option in catalog:
            if option.models:
                auto_provider = _non_blank(option.instance_id)
                auto_model = _non_blank(option.models[0].slug)
                provider = auto_provider
                model = auto_model
                break
    elif provider and not model:
        auto_model = _first_model_for_provider(catalog, provider)
        if auto_model:
            model = auto_model
    elif model and not provider:
        auto_provider = _provider_for_model(catalog, model)
        if auto_provider:
            provider = auto_provider

    changed = False
    if auto_provider and not config_provider and not env_provider:
        config.defaults.t3_provider = auto_provider
        changed = True
    if auto_model and not config_model and not env_model:
        config.defaults.t3_model = auto_model
        changed = True
    if changed:
        save_config(repo_path, config)

    return provider, model

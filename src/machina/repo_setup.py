"""Zero-command repository bootstrap helpers for the Machina TUI."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from machina.config import (
    MachinaConfig,
    config_path,
    detect_repo_config,
    load_config,
    save_config,
)


@dataclass(frozen=True)
class RepoConfigResult:
    """Result of ensuring `.machina/config.yaml` exists for a repository."""

    config: MachinaConfig
    path: Path
    created: bool


def ensure_repo_config(repo_path: Path) -> RepoConfigResult:
    """Ensure `.machina/config.yaml` exists; never overwrite an existing file."""
    path = config_path(repo_path)
    if path.exists():
        return RepoConfigResult(config=load_config(repo_path), path=path, created=False)
    config = detect_repo_config(repo_path)
    saved_path = save_config(repo_path, config)
    return RepoConfigResult(config=config, path=saved_path, created=True)

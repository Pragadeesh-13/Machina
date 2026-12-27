"""Repository configuration (`.machina/config.yaml`) and workspace path helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

CONFIG_REL_PATH = Path(".machina") / "config.yaml"


class DockerConfig(BaseModel):
    image: str = "python:3.12-slim"
    dockerfile: str | None = None
    workdir: str = "/workspace"
    holdouts_mount: str = "/holdouts"
    cpus: float = Field(default=2.0, gt=0)
    memory: str = "2g"
    timeout_seconds: int = Field(default=300, gt=0)
    network: str = "none"
    env: dict[str, str] = Field(default_factory=dict)


class GateCommands(BaseModel):
    setup: list[str] = Field(default_factory=list)
    lint: str | None = None
    typecheck: str | None = None
    test: str | None = None
    holdout: str | None = None
    benchmark: str | None = None


class DefaultsConfig(BaseModel):
    max_retries: int = Field(default=0, ge=0)
    max_parallel_tasks: int = Field(default=3, ge=1, le=20)
    base_branch: str = "main"
    t3_provider: str | None = None
    t3_model: str | None = None
    t3_thought_level: str | None = None
    t3_plan_thread_id: str | None = None
    t3_tester_thread_id: str | None = None
    t3_exec_thread_id: str | None = None
    t3_review_thread_id: str | None = None
    t3_ask_thread_id: str | None = None


class DemoConfig(BaseModel):
    enabled: bool = False
    mode: Literal["auto", "command", "playwright"] = "auto"
    command: str | None = None
    url: str | None = None
    start_server: str | None = None
    upload_strategy: Literal["release", "media_branch", "none"] = "release"
    release_tag: str = "machina-demos"
    media_branch: str = "machina-media"
    timeout_seconds: int | None = Field(default=None, gt=0)
    use_docker: bool = True
    docker_image: str = "machina-demo:latest"
    beyonder_review: bool = True


class MachinaConfig(BaseModel):
    version: int = 1
    docker: DockerConfig = Field(default_factory=DockerConfig)
    gates: GateCommands = Field(default_factory=GateCommands)
    defaults: DefaultsConfig = Field(default_factory=DefaultsConfig)
    demo: DemoConfig = Field(default_factory=DemoConfig)


def machina_dir(repo_path: Path) -> Path:
    return repo_path.resolve() / ".machina"


def config_path(repo_path: Path) -> Path:
    return repo_path.resolve() / CONFIG_REL_PATH


def run_dir(repo_path: Path, run_id: str) -> Path:
    return machina_dir(repo_path) / "runs" / run_id


def holdouts_dir(repo_path: Path, run_id: str) -> Path:
    return run_dir(repo_path, run_id) / "holdouts"


def worktrees_dir(repo_path: Path, run_id: str) -> Path:
    return run_dir(repo_path, run_id) / "worktrees"


def demos_dir(repo_path: Path, run_id: str) -> Path:
    return run_dir(repo_path, run_id) / "demos"


def _detect_base_branch(repo_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        branch = proc.stdout.strip()
        if branch and branch != "HEAD":
            return branch
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return "main"


def _default_python_image() -> str:
    """Always default Python repos to `machina-dev:latest` (auto-built with ruff & pytest)."""
    return "machina-dev:latest"


def detect_repo_config(repo_path: Path) -> MachinaConfig:
    """Inspect a target repository and infer a starter `.machina/config.yaml`."""
    repo_path = repo_path.resolve()
    base_branch = _detect_base_branch(repo_path)

    if (repo_path / "pyproject.toml").exists() or (repo_path / "requirements.txt").exists():
        return MachinaConfig(
            docker=DockerConfig(image=_default_python_image()),
            gates=GateCommands(
                lint="ruff check --ignore EXE002 .",
                test="pytest",
                holdout="pytest /holdouts",
            ),
            defaults=DefaultsConfig(base_branch=base_branch),
        )

    for py_sub in ("backend", "api", "server"):
        sub_dir = repo_path / py_sub
        if (sub_dir / "pyproject.toml").exists() or (sub_dir / "requirements.txt").exists():
            return MachinaConfig(
                docker=DockerConfig(image=_default_python_image()),
                gates=GateCommands(
                    lint=f"ruff check --ignore EXE002 {py_sub}",
                    test=f"pytest {py_sub}",
                    holdout="pytest /holdouts",
                ),
                defaults=DefaultsConfig(base_branch=base_branch),
            )

    if (repo_path / "package.json").exists():
        return MachinaConfig(
            docker=DockerConfig(image="node:20-slim"),
            gates=GateCommands(
                lint="npm run lint",
                typecheck="npm run typecheck",
                test="npm test",
                holdout="npx vitest run /holdouts",
            ),
            defaults=DefaultsConfig(base_branch=base_branch),
        )

    if (repo_path / "go.mod").exists():
        return MachinaConfig(
            docker=DockerConfig(image="golang:1.22"),
            gates=GateCommands(
                lint="go vet ./...",
                test="go test ./...",
                holdout="go test /holdouts/...",
            ),
            defaults=DefaultsConfig(base_branch=base_branch),
        )

    if (repo_path / "Cargo.toml").exists():
        return MachinaConfig(
            docker=DockerConfig(image="rust:1.80-slim"),
            gates=GateCommands(
                lint="cargo clippy -- -D warnings",
                test="cargo test",
                holdout="cargo test --test '*'",
            ),
            defaults=DefaultsConfig(base_branch=base_branch),
        )

    return MachinaConfig(
        docker=DockerConfig(image="ubuntu:24.04"),
        gates=GateCommands(
            test="echo 'Configure gates.test in .machina/config.yaml'",
            holdout="echo 'Configure gates.holdout in .machina/config.yaml'",
        ),
        defaults=DefaultsConfig(base_branch=base_branch),
    )


def save_config(repo_path: Path, config: MachinaConfig) -> Path:
    """Persist `.machina/config.yaml` for the target repository."""
    target = config_path(repo_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = config.model_dump(mode="json", exclude_none=True)
    target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return target


def load_config(repo_path: Path) -> MachinaConfig:
    """Load `.machina/config.yaml` from the target repository."""
    target = config_path(repo_path)
    if not target.exists():
        raise FileNotFoundError(
            f"Machina config not found at {target}. Run `machina init` in {repo_path} first."
        )
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return MachinaConfig.model_validate(raw)

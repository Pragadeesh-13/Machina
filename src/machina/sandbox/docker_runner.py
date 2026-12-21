"""Docker-only sandbox runner with read-only (:ro) holdout mounts and resource caps."""

from __future__ import annotations

import re
import subprocess
import time
import uuid
from pathlib import Path

from machina.config import DockerConfig
from machina.models import CheckResult


class DockerUnavailableError(RuntimeError):
    """Raised immediately when the Docker CLI or daemon is unavailable."""


class DockerRunner:
    """Executes verification commands strictly inside isolated Docker containers."""

    def __init__(self, config: DockerConfig) -> None:
        self.config = config

    def ensure_available(self) -> str:
        """Fail fast if Docker CLI or daemon is not reachable."""
        try:
            proc = subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except FileNotFoundError as exc:
            raise DockerUnavailableError(
                "Docker CLI was not found on PATH. Machina requires Docker for sandboxed verification."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise DockerUnavailableError(
                "Timed out checking Docker daemon status. Ensure Docker Desktop / daemon is running."
            ) from exc

        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            raise DockerUnavailableError(
                f"Docker daemon is not running or unreachable: {detail}"
            )
        return proc.stdout.strip()

    def build_command(
        self,
        *,
        worktree_path: Path,
        command: str,
        container_name: str,
        holdouts_path: Path | None = None,
        setup_commands: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> list[str]:
        """Build the `docker run` argv with resource caps and `:ro` holdout mount."""
        argv: list[str] = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--cpus",
            str(self.config.cpus),
            "--memory",
            self.config.memory,
            "--network",
            self.config.network,
            "-w",
            self.config.workdir,
            "-v",
            f"{worktree_path.resolve()}:{self.config.workdir}",
        ]

        if holdouts_path is not None:
            resolved_holdouts = holdouts_path.resolve()
            argv.extend(
                ["-v", f"{resolved_holdouts}:{self.config.holdouts_mount}:ro"]
            )

        merged_env = {**self.config.env, **(extra_env or {})}
        for key, value in merged_env.items():
            argv.extend(["-e", f"{key}={value}"])

        full_script = " && ".join([*(setup_commands or []), command])
        argv.extend([self.config.image, "sh", "-lc", full_script])
        return argv

    def run_command(
        self,
        *,
        name: str,
        command: str,
        worktree_path: Path,
        holdouts_path: Path | None = None,
        setup_commands: list[str] | None = None,
        timeout_seconds: int | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> CheckResult:
        """Run a single check command inside a fresh Docker container."""
        self.ensure_available()

        timeout = timeout_seconds or self.config.timeout_seconds
        container_name = f"machina-{uuid.uuid4().hex[:12]}"
        argv = self.build_command(
            worktree_path=worktree_path,
            command=command,
            container_name=container_name,
            holdouts_path=holdouts_path,
            setup_commands=setup_commands,
            extra_env=extra_env,
        )

        start = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            duration_ms = int((time.monotonic() - start) * 1000)
            return CheckResult(
                name=name,
                command=command,
                exit_code=proc.returncode,
                passed=proc.returncode == 0,
                stdout=proc.stdout,
                stderr=proc.stderr,
                duration_ms=duration_ms,
                timed_out=False,
            )
        except subprocess.TimeoutExpired as exc:
            # Force-remove the timed-out container so it doesn't linger in the background.
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            duration_ms = int((time.monotonic() - start) * 1000)
            stdout = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            stderr = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            return CheckResult(
                name=name,
                command=command,
                exit_code=124,
                passed=False,
                stdout=stdout,
                stderr=f"{stderr}\n[machina] Container timed out after {timeout}s.".strip(),
                duration_ms=duration_ms,
                timed_out=True,
            )


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def sanitize_trace(
    checks: list[CheckResult],
    *,
    holdouts_mount: str = "/holdouts",
    max_chars: int = 4000,
) -> str:
    """Build a sanitized failure trace without leaking holdout test file contents."""
    sections: list[str] = []
    holdout_path_re = re.compile(rf"{re.escape(holdouts_mount)}/[^\s:]+")

    for check in checks:
        if check.passed:
            continue
        raw = "\n".join(part for part in (check.stdout, check.stderr) if part)
        raw = _ANSI_ESCAPE_RE.sub("", raw).replace("\r", "").strip()
        if check.name == "holdout":
            # Strip lines that quote holdout source code (e.g. pytest `>   assert ...` lines
            # or numbered source context) while keeping test names and assertion summaries.
            filtered_lines: list[str] = []
            for line in raw.splitlines():
                stripped = line.lstrip()
                if stripped.startswith(">") and not stripped.startswith(">>>"):
                    continue
                line = holdout_path_re.sub("<holdout>", line)
                filtered_lines.append(line)
            raw = "\n".join(filtered_lines).strip()

        header = f"=== {check.name} (exit {check.exit_code}) ==="
        sections.append(f"{header}\n{raw}" if raw else header)

    combined = "\n\n".join(sections)
    if len(combined) > max_chars:
        combined = combined[: max_chars - 32] + "\n... [truncated by machina]"
    return combined

"""Docker-only sandbox runner with read-only (:ro) holdout mounts and resource caps."""

from __future__ import annotations

import re
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from machina.config import DockerConfig
from machina.models import CheckResult

DEFAULT_DOCKER_PROBE_TTL_SECONDS: float = 30.0
DEFAULT_DB_PROBE_TTL_SECONDS: float = 15.0

_DOCKER_DAEMON_ERROR_PATTERNS: tuple[str, ...] = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
    "docker daemon is not running",
    "failed to connect to the docker api",
    "open //./pipe/docker",
    "docker.sock",
    "the system cannot find the file specified",
)


class ReadinessProbeCache:
    """Thread-safe TTL-bounded cache for infrastructure readiness probes."""

    def __init__(
        self,
        *,
        default_ttl_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._default_ttl = max(0.0, float(default_ttl_seconds))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any) -> tuple[bool, Any]:
        """Return `(True, value)` on a live hit, or `(False, None)` on miss/expiry."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return (False, None)
            expires_at, value = entry
            if self._clock() >= expires_at:
                self._entries.pop(key, None)
                return (False, None)
            return (True, value)

    def set(self, key: Any, value: Any, *, ttl_seconds: float | None = None) -> None:
        """Store `value` under `key` for `ttl_seconds` (evicting if TTL <= 0)."""
        ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        with self._lock:
            if ttl <= 0:
                self._entries.pop(key, None)
                return
            self._entries[key] = (self._clock() + ttl, value)

    def invalidate(self, key: Any | None = None) -> None:
        """Evict a single key, or clear the entire cache when `key` is None."""
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)

    def invalidate_matching(self, predicate: Callable[[Any], bool]) -> None:
        """Evict all cached entries whose keys satisfy `predicate`."""
        with self._lock:
            stale = [k for k in self._entries if predicate(k)]
            for k in stale:
                self._entries.pop(k, None)


_DOCKER_PROBE_CACHE = ReadinessProbeCache(default_ttl_seconds=DEFAULT_DOCKER_PROBE_TTL_SECONDS)
_DB_PROBE_CACHE = ReadinessProbeCache(default_ttl_seconds=DEFAULT_DB_PROBE_TTL_SECONDS)


def invalidate_docker_probe_cache() -> None:
    """Clear the process-wide cached Docker daemon readiness probe."""
    _DOCKER_PROBE_CACHE.invalidate()


def invalidate_db_probe_cache(database_url: str | None = None) -> None:
    """Clear cached PostgreSQL readiness probes (all URLs or a specific URL)."""
    if database_url is None:
        _DB_PROBE_CACHE.invalidate()
        return
    _DB_PROBE_CACHE.invalidate_matching(
        lambda k: k == database_url or (isinstance(k, tuple) and bool(k) and k[0] == database_url)
    )


def probe_postgres_ready(
    database_url: str,
    *,
    ttl_seconds: float = DEFAULT_DB_PROBE_TTL_SECONDS,
    force_refresh: bool = False,
    timeout: float = 0.25,
    cache: ReadinessProbeCache | None = None,
) -> bool:
    """Check TCP reachability for PostgreSQL with TTL caching and immediate error eviction."""
    active_cache = cache if cache is not None else _DB_PROBE_CACHE
    cache_key = (database_url, id(socket.create_connection))
    if not force_refresh and ttl_seconds > 0:
        hit, cached = active_cache.get(cache_key)
        if hit:
            return bool(cached)

    parsed = urlparse(database_url)
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    try:
        with socket.create_connection((host, port), timeout=timeout):
            active_cache.set(cache_key, True, ttl_seconds=ttl_seconds)
            return True
    except OSError:
        active_cache.invalidate(cache_key)
        return False


def _is_docker_daemon_error(stderr: str, stdout: str = "", returncode: int = 0) -> bool:
    """Detect whether a failed `docker run` invocation failed due to daemon connectivity."""
    combined = f"{stderr}\n{stdout}".lower()
    if any(pat in combined for pat in _DOCKER_DAEMON_ERROR_PATTERNS):
        return True
    return returncode == 125 and (
        "daemon" in combined or "connect" in combined or "pipe" in combined
    )


class DockerUnavailableError(RuntimeError):
    """Raised immediately when the Docker CLI or daemon is unavailable."""


class DockerRunner:
    """Executes verification commands strictly inside isolated Docker containers."""

    def __init__(
        self,
        config: DockerConfig,
        *,
        probe_ttl_seconds: float = DEFAULT_DOCKER_PROBE_TTL_SECONDS,
        probe_cache: ReadinessProbeCache | None = None,
    ) -> None:
        self.config = config
        self._probe_ttl_seconds = float(probe_ttl_seconds)
        self._probe_cache = probe_cache if probe_cache is not None else _DOCKER_PROBE_CACHE

    @staticmethod
    def _availability_cache_key() -> tuple[str, int]:
        return ("docker_info", id(subprocess.run))

    def invalidate_availability_cache(self) -> None:
        """Evict cached Docker daemon availability results for this runner's cache."""
        self._probe_cache.invalidate_matching(
            lambda k: k == self._availability_cache_key()
            or (isinstance(k, tuple) and bool(k) and k[0] == "docker_info")
        )

    def ensure_available(self, *, force_refresh: bool = False) -> str:
        """Fail fast if Docker CLI or daemon is not reachable (with bounded TTL caching)."""
        cache_key = self._availability_cache_key()
        if not force_refresh and self._probe_ttl_seconds > 0:
            hit, cached_version = self._probe_cache.get(cache_key)
            if hit:
                return str(cached_version)

        try:
            proc = subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
        except FileNotFoundError as exc:
            self.invalidate_availability_cache()
            raise DockerUnavailableError(
                "Docker CLI was not found on PATH. Machina requires Docker for sandboxed verification."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            self.invalidate_availability_cache()
            raise DockerUnavailableError(
                "Timed out checking Docker daemon status. Ensure Docker Desktop / daemon is running."
            ) from exc

        if proc.returncode != 0:
            self.invalidate_availability_cache()
            detail = proc.stderr.strip() or proc.stdout.strip()
            raise DockerUnavailableError(
                f"Docker daemon is not running or unreachable: {detail}"
            )
        version = proc.stdout.strip()
        self._probe_cache.set(cache_key, version, ttl_seconds=self._probe_ttl_seconds)
        return version

    def build_command(
        self,
        *,
        worktree_path: Path,
        command: str,
        container_name: str,
        holdouts_path: Path | None = None,
        setup_commands: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
        image_override: str | None = None,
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
        effective_image = image_override or self.config.image
        argv.extend([effective_image, "sh", "-lc", full_script])
        return argv

    @staticmethod
    def _is_missing_python_tool(proc_returncode: int, stderr: str, stdout: str) -> bool:
        """Detect exit 127 when a bare python:* image lacks ruff or pytest."""
        if proc_returncode != 127:
            return False
        combined = f"{stderr}\n{stdout}".lower()
        return any(
            pat in combined
            for pat in ("ruff: not found", "pytest: not found", "ruff: command not found", "pytest: command not found")
        )

    @staticmethod
    def _is_missing_image_error(proc_returncode: int, stderr: str, image: str) -> bool:
        if proc_returncode != 125:
            return False
        low = (stderr or "").lower()
        return "unable to find image" in low or f"pull access denied for {image.lower()}" in low

    def _ensure_dev_image_built(self) -> None:
        from machina.setup import build_dev_sandbox_image, docker_image_exists

        if not docker_image_exists("machina-dev:latest"):
            build_res = build_dev_sandbox_image(image="machina-dev:latest")
            if not build_res.ok:
                raise DockerUnavailableError(
                    f"Failed to auto-build machina-dev:latest: {build_res.detail}"
                )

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
        effective_image = self.config.image
        argv = self.build_command(
            worktree_path=worktree_path,
            command=command,
            container_name=container_name,
            holdouts_path=holdouts_path,
            setup_commands=setup_commands,
            extra_env=extra_env,
            image_override=effective_image,
        )

        start = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            # Auto-build machina-dev:latest if missing, or auto-upgrade bare python:3.*-slim
            # configs that hit `ruff: not found` / `pytest: not found` (exit 127).
            should_retry_with_dev = (
                effective_image == "machina-dev:latest"
                and self._is_missing_image_error(proc.returncode, proc.stderr, effective_image)
            ) or (
                bool(re.match(r"^python:3\.\d+(-slim)?$", (effective_image or "").strip()))
                and self._is_missing_python_tool(proc.returncode, proc.stderr, proc.stdout)
            )
            if should_retry_with_dev:
                self._ensure_dev_image_built()
                retry_container = f"machina-{uuid.uuid4().hex[:12]}"
                retry_argv = self.build_command(
                    worktree_path=worktree_path,
                    command=command,
                    container_name=retry_container,
                    holdouts_path=holdouts_path,
                    setup_commands=setup_commands,
                    extra_env=extra_env,
                    image_override="machina-dev:latest",
                )
                proc = subprocess.run(
                    retry_argv,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            duration_ms = int((time.monotonic() - start) * 1000)
            if proc.returncode != 0 and _is_docker_daemon_error(
                proc.stderr, proc.stdout, proc.returncode
            ):
                self.invalidate_availability_cache()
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
        except FileNotFoundError as exc:
            self.invalidate_availability_cache()
            raise DockerUnavailableError(
                "Docker CLI was not found on PATH. Machina requires Docker for sandboxed verification."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            # Force-remove the timed-out container so it doesn't linger in the background.
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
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

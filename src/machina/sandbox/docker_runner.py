"""Docker-only sandbox runner with read-only (:ro) holdout mounts and resource caps."""

from __future__ import annotations

import hashlib
import re
import shutil
import socket
import subprocess
import tempfile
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
_BUILT_REPO_IMAGES: set[str] = set()
_BUILT_REPO_IMAGES_LOCK = threading.Lock()
_TAG_BUILD_LOCKS: dict[str, threading.Lock] = {}


def _lock_for_image_tag(tag: str) -> threading.Lock:
    with _BUILT_REPO_IMAGES_LOCK:
        lock = _TAG_BUILD_LOCKS.get(tag)
        if lock is None:
            lock = threading.Lock()
            _TAG_BUILD_LOCKS[tag] = lock
        return lock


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
        effective_image = image_override or self.config.image
        if (
            effective_image.startswith(("machina-dev:", "machina-env-"))
            and "PYTHONPATH" not in merged_env
        ):
            py_paths = self._python_paths_for_worktree(worktree_path)
            merged_env["PYTHONPATH"] = ":".join(py_paths)
        for key, value in merged_env.items():
            argv.extend(["-e", f"{key}={value}"])

        full_script = " && ".join([*(setup_commands or []), command])
        argv.extend([effective_image, "sh", "-lc", full_script])
        return argv

    _PYTHON_MANIFEST_DIRS: tuple[str, ...] = ("", "backend", "api", "server", "app", "service")
    _PYTHON_MANIFEST_NAMES: tuple[str, ...] = (
        "pyproject.toml",
        "requirements.txt",
        "requirements-dev.txt",
    )
    _NODE_MANIFEST_DIRS: tuple[str, ...] = ("", "frontend", "web", "client", "app")

    @classmethod
    def _find_python_manifests(cls, worktree_path: Path) -> list[tuple[str, Path]]:
        """Discover Python dependency manifests at repo root and common monorepo subdirs."""
        found: list[tuple[str, Path]] = []
        for sub in cls._PYTHON_MANIFEST_DIRS:
            base = worktree_path / sub if sub else worktree_path
            if not base.is_dir():
                continue
            for name in cls._PYTHON_MANIFEST_NAMES:
                candidate = base / name
                if candidate.is_file():
                    rel = f"{sub}/{name}" if sub else name
                    found.append((rel, candidate))
        return found

    def _python_paths_for_worktree(self, worktree_path: Path) -> list[str]:
        """Build container `PYTHONPATH` entries for root and any nested Python subdirs."""
        wd = self.config.workdir.rstrip("/")
        paths = [f"{wd}/src", wd]
        for sub in self._PYTHON_MANIFEST_DIRS:
            if not sub:
                continue
            sub_dir = worktree_path / sub
            if sub_dir.is_dir() and any(
                (sub_dir / name).is_file() for name in self._PYTHON_MANIFEST_NAMES
            ):
                paths.extend([f"{wd}/{sub}/src", f"{wd}/{sub}"])
        return paths

    @classmethod
    def _find_node_manifest_dir(cls, worktree_path: Path) -> Path | None:
        """Return the directory containing `package.json` (root or common frontend subdir)."""
        for sub in cls._NODE_MANIFEST_DIRS:
            base = worktree_path / sub if sub else worktree_path
            if (base / "package.json").is_file():
                return base
        return None

    @staticmethod
    def _is_missing_python_tool(proc_returncode: int, stderr: str, stdout: str) -> bool:
        """Detect exit 127 when a bare python:* image lacks ruff or pytest."""
        if proc_returncode != 127:
            return False
        combined = f"{stderr}\n{stdout}".lower()
        return any(
            pat in combined
            for pat in (
                "ruff: not found",
                "pytest: not found",
                "ruff: command not found",
                "pytest: command not found",
            )
        )

    @staticmethod
    def _is_missing_python_module(proc_returncode: int, stderr: str, stdout: str) -> bool:
        if proc_returncode == 0:
            return False
        combined = f"{stderr}\n{stdout}"
        return "ModuleNotFoundError: No module named" in combined

    @staticmethod
    def _is_missing_image_error(proc_returncode: int, stderr: str, image: str) -> bool:
        if proc_returncode != 125:
            return False
        low = (stderr or "").lower()
        return "unable to find image" in low or f"pull access denied for {image.lower()}" in low

    def _ensure_dev_image_built(self) -> None:
        from machina.setup import build_dev_sandbox_image, docker_image_exists

        with _lock_for_image_tag("machina-dev:latest"):
            if not docker_image_exists("machina-dev:latest"):
                build_res = build_dev_sandbox_image(image="machina-dev:latest")
                if not build_res.ok:
                    raise DockerUnavailableError(
                        f"Failed to auto-build machina-dev:latest: {build_res.detail}"
                    )

    def _ensure_python_repo_image(self, worktree_path: Path) -> str:
        """Build/reuse a cached Docker image with the target Python repo's dependencies."""
        manifests = self._find_python_manifests(worktree_path)
        if not manifests:
            self._ensure_dev_image_built()
            return "machina-dev:latest"

        hasher = hashlib.sha256()
        for rel, mf in manifests:
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(mf.read_bytes())
            hasher.update(b"\0")
        tag = f"machina-env-{hasher.hexdigest()[:12]}:latest"

        with _BUILT_REPO_IMAGES_LOCK:
            if tag in _BUILT_REPO_IMAGES:
                return tag

        with _lock_for_image_tag(tag):
            with _BUILT_REPO_IMAGES_LOCK:
                if tag in _BUILT_REPO_IMAGES:
                    return tag

            from machina.setup import docker_image_exists

            if docker_image_exists(tag):
                with _BUILT_REPO_IMAGES_LOCK:
                    _BUILT_REPO_IMAGES.add(tag)
                return tag

            self._ensure_dev_image_built()
            tmp_dir = Path(tempfile.mkdtemp(prefix="machina-env-build-"))
            try:
                for rel, mf in manifests:
                    dest = tmp_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(mf, dest)
                py_env_path = ":".join(self._python_paths_for_worktree(worktree_path))
                dockerfile = (
                    "FROM machina-dev:latest\n"
                    "WORKDIR /workspace\n"
                    f"ENV PYTHONPATH={py_env_path}\n"
                    "COPY . /tmp/machina-deps/\n"
                    "RUN python - <<'PY'\n"
                    "import pathlib, subprocess, sys, tomllib\n"
                    "deps_dir = pathlib.Path('/tmp/machina-deps')\n"
                    "pkgs = []\n"
                    "for pyp in sorted(deps_dir.rglob('pyproject.toml')):\n"
                    "    data = tomllib.loads(pyp.read_text(encoding='utf-8'))\n"
                    "    proj = data.get('project') or {}\n"
                    "    pkgs.extend(proj.get('dependencies') or [])\n"
                    "    opt = proj.get('optional-dependencies') or {}\n"
                    "    for grp in ('dev', 'test', 'tests'):\n"
                    "        pkgs.extend(opt.get(grp) or [])\n"
                    "if pkgs:\n"
                    "    subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', *pkgs])\n"
                    "for req_name in ('requirements.txt', 'requirements-dev.txt'):\n"
                    "    for req in sorted(deps_dir.rglob(req_name)):\n"
                    "        subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', '-r', str(req)])\n"
                    "PY\n"
                    "RUN rm -rf /tmp/machina-deps\n"
                )
                (tmp_dir / "Dockerfile").write_text(dockerfile, encoding="utf-8")
                proc = subprocess.run(
                    ["docker", "build", "-t", tag, str(tmp_dir)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=600,
                    check=False,
                )
                if proc.returncode != 0:
                    return "machina-dev:latest"
                with _BUILT_REPO_IMAGES_LOCK:
                    _BUILT_REPO_IMAGES.add(tag)
                return tag
            except (OSError, subprocess.SubprocessError):
                return "machina-dev:latest"
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def _ensure_node_repo_image(self, worktree_path: Path, base_image: str) -> str:
        """Build/reuse a cached Docker image with Node `node_modules` pre-installed off-mount."""
        node_dir = self._find_node_manifest_dir(worktree_path)
        if node_dir is None:
            return base_image

        lock_candidates = [
            node_dir / name
            for name in ("package.json", "package-lock.json", "npm-shrinkwrap.json")
            if (node_dir / name).is_file()
        ]
        if not lock_candidates:
            return base_image

        hasher = hashlib.sha256()
        hasher.update(base_image.encode("utf-8"))
        hasher.update(b"\0")
        for mf in lock_candidates:
            hasher.update(mf.name.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(mf.read_bytes())
            hasher.update(b"\0")
        tag = f"machina-node-{hasher.hexdigest()[:12]}:latest"

        with _BUILT_REPO_IMAGES_LOCK:
            if tag in _BUILT_REPO_IMAGES:
                return tag

        with _lock_for_image_tag(tag):
            with _BUILT_REPO_IMAGES_LOCK:
                if tag in _BUILT_REPO_IMAGES:
                    return tag

            from machina.setup import docker_image_exists

            if docker_image_exists(tag):
                with _BUILT_REPO_IMAGES_LOCK:
                    _BUILT_REPO_IMAGES.add(tag)
                return tag

            tmp_dir = Path(tempfile.mkdtemp(prefix="machina-node-build-"))
            try:
                copied_names: list[str] = []
                for mf in lock_candidates:
                    shutil.copy2(mf, tmp_dir / mf.name)
                    copied_names.append(mf.name)
                copy_lines = "\n".join(f"COPY {name} ./" for name in copied_names)
                dockerfile = (
                    f"FROM {base_image}\n"
                    "WORKDIR /opt/machina-node\n"
                    f"{copy_lines}\n"
                    "RUN if [ -f package-lock.json ] || [ -f npm-shrinkwrap.json ]; "
                    "then npm ci --no-audit --no-fund; "
                    "else npm install --no-audit --no-fund; fi\n"
                    "ENV NODE_PATH=/opt/machina-node/node_modules\n"
                    "ENV PATH=/opt/machina-node/node_modules/.bin:$PATH\n"
                    "WORKDIR /workspace\n"
                )
                (tmp_dir / "Dockerfile").write_text(dockerfile, encoding="utf-8")
                proc = subprocess.run(
                    ["docker", "build", "-t", tag, str(tmp_dir)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=600,
                    check=False,
                )
                if proc.returncode != 0:
                    return base_image
                with _BUILT_REPO_IMAGES_LOCK:
                    _BUILT_REPO_IMAGES.add(tag)
                return tag
            except (OSError, subprocess.SubprocessError):
                return base_image
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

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
        if effective_image == "machina-dev:latest" and self._find_python_manifests(worktree_path):
            effective_image = self._ensure_python_repo_image(worktree_path)
        elif (
            effective_image.startswith("node:")
            and self._find_node_manifest_dir(worktree_path) is not None
        ):
            effective_image = self._ensure_node_repo_image(worktree_path, effective_image)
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
            # Auto-build machina-dev:latest / cached repo env image if missing, or auto-upgrade
            # bare python:3.*-slim configs that hit missing ruff/pytest or ModuleNotFoundError.
            is_bare_py = bool(re.match(r"^python:3\.\d+(-slim)?$", (effective_image or "").strip()))
            should_retry_with_dev = (
                effective_image == "machina-dev:latest"
                and self._is_missing_image_error(proc.returncode, proc.stderr, effective_image)
            ) or (
                is_bare_py
                and (
                    self._is_missing_python_tool(proc.returncode, proc.stderr, proc.stdout)
                    or self._is_missing_python_module(proc.returncode, proc.stderr, proc.stdout)
                )
            )
            if should_retry_with_dev:
                retry_image = self._ensure_python_repo_image(worktree_path)
                retry_container = f"machina-{uuid.uuid4().hex[:12]}"
                container_name = retry_container
                retry_argv = self.build_command(
                    worktree_path=worktree_path,
                    command=command,
                    container_name=retry_container,
                    holdouts_path=holdouts_path,
                    setup_commands=setup_commands,
                    extra_env=extra_env,
                    image_override=retry_image,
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
            try:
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
            except (OSError, subprocess.SubprocessError):
                pass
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
        # Trim verbose pytest passing-file progress headers so failure tracebacks fit without truncation.
        for marker in ("=== FAILURES ===", "=== ERRORS ===", "=== short test summary info ==="):
            idx = raw.find(marker)
            if idx > 0:
                raw = raw[idx:].strip()
                break
        if check.name in {"holdout", "bugfix_red_first"}:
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
        else:
            raw = holdout_path_re.sub("<holdout>", raw)

        header = f"=== {check.name} (exit {check.exit_code}) ==="
        sections.append(f"{header}\n{raw}" if raw else header)

    combined = "\n\n".join(sections)
    if len(combined) > max_chars:
        combined = combined[: max_chars - 32] + "\n... [truncated by machina]"
    return combined

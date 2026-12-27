"""Shared core utility helpers used across Machina modules."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any


def normalize_rel_path(rel: str | Path | None) -> str:
    """Normalize a relative path to POSIX separators without leading `./` or `/`."""
    if rel is None:
        return ""
    text = str(rel).strip().replace("\\", "/")
    while text.startswith(("/", "./")):
        text = text[2:] if text.startswith("./") else text.lstrip("/")
    return "" if text == "." else text


def strip_json_fences(raw: str | None) -> str:
    """Strip surrounding triple-backtick Markdown code fences from a JSON string."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2:
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _try_loads_dict(candidate: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(candidate)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_json_object(raw: str | None) -> dict[str, Any]:
    """Parse a JSON object from raw text, falling back to the last JSON or SSE `data:` line."""
    if not isinstance(raw, str):
        return {}
    text = raw.strip()
    if not text:
        return {}
    direct = _try_loads_dict(text)
    if direct is not None:
        return direct
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if candidate.startswith("data:"):
            candidate = candidate[5:].strip()
        if not candidate.startswith("{"):
            continue
        parsed = _try_loads_dict(candidate)
        if parsed is not None:
            return parsed
    return {}


def parse_docker_port_output(raw: str | None) -> int | None:
    """Extract the mapped host TCP port (1..65535) from `docker port` output."""
    if not isinstance(raw, str):
        return None
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        candidate = line.rsplit(":", 1)[-1].strip()
        if candidate.isdigit():
            port = int(candidate)
            if 1 <= port <= 65535:
                return port
    return None


async def mutate_store_metrics(
    store: Any,
    run_id: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Atomically mutate `baseline_metrics` via `mutate_run_metrics` or get/update fallback."""
    mutate_fn = getattr(store, "mutate_run_metrics", None)
    if callable(mutate_fn):
        return await mutate_fn(run_id, mutator)
    run = await store.get_run(run_id)
    if run is None:
        return None
    raw = getattr(run, "baseline_metrics", None)
    current = dict(raw) if isinstance(raw, dict) else {}
    updated = mutator(current)
    final = current if updated is None else dict(updated)
    await store.update_run_metrics(run_id, final)
    return final

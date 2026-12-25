"""Dynamic T3 Code provider & model catalog discovery.

Reads the T3 Code user data directory (same source the desktop app uses) instead of
hardcoding provider/model presets:

- Enabled provider instances come from `settings.json -> providerInstances`.
- Each instance's model list comes from `providerModelPreferences[instance].modelOrder`
  and/or `providerModelPreferences[instance].hiddenModels`, plus T3's cached
  `model-manifest.json` (or `opencode models` for the OpenCode driver).
- Dynamic thinking options (per provider/model) and model labels come from T3's
  `orchestrator_capabilities` MCP tool over the running server.
- Hidden models are filtered out, and the user's favorites are surfaced first.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class T3ThinkingOption:
    option_id: str
    values: tuple[str, ...] = field(default_factory=tuple)
    default: str = ""


@dataclass(frozen=True)
class T3CapabilityModel:
    slug: str
    label: str = ""
    thinking: T3ThinkingOption | None = None


@dataclass(frozen=True)
class T3ModelOption:
    slug: str
    label: str
    thinking_option_id: str = ""
    thinking_values: tuple[str, ...] = field(default_factory=tuple)
    thinking_default: str = ""


@dataclass(frozen=True)
class T3ProviderOption:
    instance_id: str
    driver: str
    display_name: str
    models: tuple[T3ModelOption, ...] = field(default_factory=tuple)


T3CapabilitiesMap = dict[str, dict[str, T3CapabilityModel]]
_MCPRequestFn = Callable[..., tuple[int, dict[str, str], str]]

_PREFERRED_THINKING_OPTION_IDS = (
    "thought_level",
    "reasoningEffort",
    "effort",
    "variant",
    "thinking",
    "reasoning",
)
_NON_THINKING_OPTION_IDS = {
    "agent",
    "mode",
    "fastmode",
    "ultracode",
    "cyberaccessprogram",
}
_THINKING_VALUE_HINTS = {
    "auto",
    "default",
    "high",
    "low",
    "max",
    "medium",
    "minimal",
    "none",
    "off",
    "t3:default",
    "ultrathink",
    "xhigh",
}
_CAPABILITY_CACHE: dict[str, tuple[float, T3CapabilitiesMap]] = {}
_CAPABILITY_CACHE_TTL_SECONDS = 20.0


def t3_home() -> Path:
    """Return the T3 Code data directory (honours T3CODE_HOME)."""
    env = (
        os.environ.get("T3CODE_HOME")
        or os.environ.get("MACHINA_T3_HOME")
        or ""
    ).strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".t3"


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _opencode_cli_models(
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    exe = which_fn("opencode")
    if not exe:
        return []
    try:
        proc = run_fn(
            [exe, "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]


def _manifest_model_labels(manifest: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Return `{driver: {slug: label}}` from T3's model manifest."""
    out: dict[str, dict[str, str]] = {}
    providers = manifest.get("providers") or {}
    if not isinstance(providers, dict):
        return out
    for driver, entry in providers.items():
        if not isinstance(entry, dict):
            continue
        models = entry.get("models") or []
        if not isinstance(models, list):
            continue
        driver_map: dict[str, str] = {}
        for model in models:
            if isinstance(model, dict) and model.get("slug"):
                slug = str(model["slug"])
                driver_map[slug] = str(model.get("name") or slug)
        out[str(driver)] = driver_map
    return out


def _parse_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _header_value(headers: dict[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value)
    return ""


def _default_mcp_request(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], str]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8", errors="replace")
        response_headers = {
            str(key).lower(): str(value) for key, value in response.headers.items()
        }
        return int(getattr(response, "status", 200)), response_headers, body


def _decode_mcp_body(body: str) -> dict[str, Any]:
    text = (body or "").strip()
    if not text:
        return {}
    parsed = _parse_json_object(text)
    if parsed:
        return parsed
    payloads: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        item = _parse_json_object(stripped[5:].strip())
        if item:
            payloads.append(item)
    for payload in reversed(payloads):
        if "result" in payload or "error" in payload or "id" in payload:
            return payload
    return payloads[-1] if payloads else {}


def _thinking_option_from_raw(raw_options: object) -> T3ThinkingOption | None:
    if not isinstance(raw_options, list):
        return None
    candidates: list[T3ThinkingOption] = []
    for raw in raw_options:
        if not isinstance(raw, dict):
            continue
        option_id = str(raw.get("id") or "").strip()
        raw_values = raw.get("values")
        if not option_id or not isinstance(raw_values, list) or not raw_values:
            continue
        if not all(isinstance(value, str) and value.strip() for value in raw_values):
            continue
        values: list[str] = []
        for raw_value in raw_values:
            value = str(raw_value).strip()
            if value not in values:
                values.append(value)
        raw_default = raw.get("default")
        default = str(raw_default).strip() if isinstance(raw_default, str) else ""
        if default not in values:
            default = ""
        candidates.append(
            T3ThinkingOption(option_id=option_id, values=tuple(values), default=default)
        )
    by_id = {candidate.option_id: candidate for candidate in candidates}
    for preferred_id in _PREFERRED_THINKING_OPTION_IDS:
        if preferred_id in by_id:
            return by_id[preferred_id]
    for candidate in candidates:
        if candidate.option_id.lower() in _NON_THINKING_OPTION_IDS:
            continue
        lowered_values = {value.lower() for value in candidate.values}
        if lowered_values & _THINKING_VALUE_HINTS:
            return candidate
    return None


def _parse_t3_capabilities(data: dict[str, Any]) -> T3CapabilitiesMap:
    raw_providers = data.get("providers")
    if not isinstance(raw_providers, list):
        return {}
    result: T3CapabilitiesMap = {}
    for raw_provider in raw_providers:
        if not isinstance(raw_provider, dict):
            continue
        instance_id = str(raw_provider.get("providerInstanceId") or "").strip()
        raw_models = raw_provider.get("models")
        if not instance_id or not isinstance(raw_models, list):
            continue
        models: dict[str, T3CapabilityModel] = {}
        for raw_model in raw_models:
            if not isinstance(raw_model, dict):
                continue
            slug = str(raw_model.get("id") or "").strip()
            if not slug:
                continue
            models[slug] = T3CapabilityModel(
                slug=slug,
                label=str(raw_model.get("label") or "").strip(),
                thinking=_thinking_option_from_raw(raw_model.get("options")),
            )
        if models:
            result[instance_id] = models
    return result


def _mcp_tool_payload(body: str) -> dict[str, Any]:
    response = _decode_mcp_body(body)
    result = response.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        return {}
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parsed = _parse_json_object(item["text"])
                if parsed:
                    return parsed
    return {}


def load_t3_capabilities(
    home: Path | None = None,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    request_fn: _MCPRequestFn | None = None,
    timeout: int = 10,
) -> T3CapabilitiesMap:
    """Fetch live provider/model thinking options from T3's MCP capabilities tool.

    T3's MCP endpoint accepts only MCP client sessions, so we mint a short-lived
    session via the local `t3 auth session issue` CLI, query the running server's
    `orchestrator_capabilities` tool, then close and revoke the session. Any
    failure degrades gracefully to an empty map (no hardcoded fallback modes).
    """
    base = (home or t3_home()).expanduser()
    userdata = base / "userdata"
    runtime_file = userdata / "server-runtime.json"
    runtime = _load_json(runtime_file)
    origin = (
        str(runtime.get("origin") or os.environ.get("MACHINA_T3_ORIGIN") or "")
        .strip()
        .rstrip("/")
    )
    if not origin:
        return {}

    use_cache = request_fn is None and which_fn is shutil.which and run_fn is subprocess.run
    cache_key = ""
    if use_cache:
        runtime_mtime = runtime_file.stat().st_mtime_ns if runtime_file.exists() else 0
        settings_file = userdata / "settings.json"
        settings_mtime = settings_file.stat().st_mtime_ns if settings_file.exists() else 0
        cache_key = f"{origin}:{runtime_mtime}:{settings_mtime}"
        cached = _CAPABILITY_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < _CAPABILITY_CACHE_TTL_SECONDS:
            return cached[1]

    t3_bin = which_fn("t3")
    if not t3_bin:
        return {}

    try:
        issue_proc = run_fn(
            [
                t3_bin,
                "auth",
                "session",
                "issue",
                "--json",
                "--scope",
                "orchestration:read",
                "--ttl",
                "1m",
                "--subject",
                "mcp-client",
                "--label",
                "machina-t3-catalog",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if issue_proc.returncode != 0:
        return {}
    issue = _parse_json_object(issue_proc.stdout or "")
    token = str(issue.get("token") or "").strip()
    issued_session_id = str(issue.get("sessionId") or "").strip()
    if not token:
        return {}

    requester = request_fn or _default_mcp_request
    mcp_url = f"{origin}/mcp"
    base_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }
    mcp_session_id = ""
    result: T3CapabilitiesMap = {}
    try:
        status, response_headers, _ = requester(
            "POST",
            mcp_url,
            dict(base_headers),
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "machina", "version": "1.0"},
                },
            },
            timeout=timeout,
        )
        if status >= 400:
            return {}
        mcp_session_id = _header_value(response_headers, "mcp-session-id")
        session_headers = dict(base_headers)
        if mcp_session_id:
            session_headers["mcp-session-id"] = mcp_session_id
        requester(
            "POST",
            mcp_url,
            dict(session_headers),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            timeout=timeout,
        )
        status, _, body = requester(
            "POST",
            mcp_url,
            dict(session_headers),
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "orchestrator_capabilities", "arguments": {}},
            },
            timeout=timeout,
        )
        if status < 400:
            result = _parse_t3_capabilities(_mcp_tool_payload(body))
    except Exception:  # noqa: BLE001
        result = {}
    finally:
        if mcp_session_id:
            with suppress(Exception):
                close_headers = dict(base_headers)
                close_headers["mcp-session-id"] = mcp_session_id
                requester("DELETE", mcp_url, close_headers, None, timeout=min(timeout, 5))
        if issued_session_id:
            with suppress(Exception):
                run_fn(
                    [t3_bin, "auth", "session", "revoke", issued_session_id],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=min(timeout, 5),
                )
    if use_cache and result:
        _CAPABILITY_CACHE[cache_key] = (time.monotonic(), result)
    return result


def load_t3_catalog(
    home: Path | None = None,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    capabilities_fn: Callable[[], T3CapabilitiesMap] | None = None,
) -> list[T3ProviderOption]:
    """Dynamically load enabled T3 Code providers, models, and thinking options."""
    base = (home or t3_home()).expanduser()
    userdata = base / "userdata"
    settings = _load_json(userdata / "settings.json")
    manifest_doc = _load_json(userdata / "model-manifest.json")
    manifest = manifest_doc.get("manifest") if isinstance(manifest_doc.get("manifest"), dict) else manifest_doc
    if not isinstance(manifest, dict):
        manifest = {}

    capabilities = (
        capabilities_fn()
        if capabilities_fn is not None
        else load_t3_capabilities(base, which_fn=which_fn, run_fn=run_fn)
    )
    if not isinstance(capabilities, dict):
        capabilities = {}

    instances = settings.get("providerInstances") or {}
    if not isinstance(instances, dict):
        return []
    prefs = settings.get("providerModelPreferences") or {}
    if not isinstance(prefs, dict):
        prefs = {}
    favorites = settings.get("favorites") or []
    if not isinstance(favorites, list):
        favorites = []

    labels_by_driver = _manifest_model_labels(manifest)
    current_by_driver = manifest.get("currentModels") or {}
    if not isinstance(current_by_driver, dict):
        current_by_driver = {}

    opencode_cli_cache: list[str] | None = None
    catalog: list[T3ProviderOption] = []

    for instance_id, raw_cfg in instances.items():
        if not isinstance(raw_cfg, dict):
            continue
        if raw_cfg.get("enabled") is False:
            continue
        driver = str(raw_cfg.get("driver") or instance_id)
        display_name = str(raw_cfg.get("displayName") or driver or instance_id)
        pref = prefs.get(instance_id) or prefs.get(driver) or {}
        if not isinstance(pref, dict):
            pref = {}
        hidden = {str(x) for x in (pref.get("hiddenModels") or []) if x}
        order = [
            str(x)
            for x in (pref.get("modelOrder") or [])
            if x and str(x) not in hidden
        ]

        model_caps = capabilities.get(str(instance_id))
        if not isinstance(model_caps, dict):
            model_caps = {}

        labels = labels_by_driver.get(driver, {})
        current = [
            str(x)
            for x in (current_by_driver.get(driver) or [])
            if x and str(x) not in hidden
        ]

        candidates: list[str] = []
        if driver == "opencode":
            if opencode_cli_cache is None:
                opencode_cli_cache = _opencode_cli_models(which_fn=which_fn, run_fn=run_fn)
            candidates = list(opencode_cli_cache)
            # opencode CLI output may omit names not installed in its cache; keep
            # ordered entries/favorites even if the CLI didn't list them.
            candidates = order + [s for s in candidates if s not in order]
        elif order:
            candidates = order + [s for s in current if s not in order]
        else:
            candidates = current

        if not candidates:
            candidates = list(labels.keys())

        # Surface the user's favorites for this provider first.
        fav_models = [
            str(fav.get("model"))
            for fav in favorites
            if isinstance(fav, dict)
            and str(fav.get("provider") or "") == instance_id
            and fav.get("model")
            and str(fav["model"]) not in hidden
        ]
        seen: set[str] = set()
        ordered: list[str] = []
        for slug in [*fav_models, *candidates]:
            slug = str(slug).strip()
            if not slug or slug in hidden or slug in seen:
                continue
            seen.add(slug)
            ordered.append(slug)

        model_options: list[T3ModelOption] = []
        for slug in ordered:
            cap = model_caps.get(slug)
            cap_label = cap.label if isinstance(cap, T3CapabilityModel) else ""
            thinking = cap.thinking if isinstance(cap, T3CapabilityModel) else None
            model_options.append(
                T3ModelOption(
                    slug=slug,
                    label=cap_label or labels.get(slug, slug),
                    thinking_option_id=thinking.option_id if thinking is not None else "",
                    thinking_values=thinking.values if thinking is not None else (),
                    thinking_default=thinking.default if thinking is not None else "",
                )
            )
        models = tuple(model_options)
        catalog.append(
            T3ProviderOption(
                instance_id=str(instance_id),
                driver=driver,
                display_name=display_name,
                models=models,
            )
        )

    return catalog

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
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from machina.t3_transport import (
    MCPRequestFn,
    issue_t3_auth_session,
    mcp_base_headers,
    mcp_close_session,
    mcp_http_request,
    mcp_initialize_session,
    read_t3_runtime_origin,
    revoke_t3_auth_session,
    run_t3_subprocess,
    t3_home_dir,
)
from machina.utils import parse_json_object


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
_MCPRequestFn = MCPRequestFn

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
    return t3_home_dir()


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
        proc = run_t3_subprocess(run_fn, [exe, "models"], timeout=15)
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
        out[str(driver)] = {
            str(m["slug"]): str(m.get("name") or m["slug"])
            for m in models
            if isinstance(m, dict) and m.get("slug")
        }
    return out


def _decode_mcp_body(body: str) -> dict[str, Any]:
    text = (body or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    payloads: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        item = parse_json_object(stripped[5:].strip())
        if item:
            payloads.append(item)
    for payload in reversed(payloads):
        if "result" in payload or "error" in payload or "id" in payload:
            return payload
    return payloads[-1] if payloads else parse_json_object(text)


def _parse_thinking_candidate(raw: object) -> T3ThinkingOption | None:
    if not isinstance(raw, dict):
        return None
    option_id = str(raw.get("id") or "").strip()
    raw_values = raw.get("values")
    if not option_id or not isinstance(raw_values, list) or not raw_values:
        return None
    if not all(isinstance(v, str) and v.strip() for v in raw_values):
        return None
    values = list(dict.fromkeys(str(v).strip() for v in raw_values))
    raw_default = raw.get("default")
    default = str(raw_default).strip() if isinstance(raw_default, str) else ""
    if default not in values:
        default = ""
    return T3ThinkingOption(option_id=option_id, values=tuple(values), default=default)


def _thinking_option_from_raw(raw_options: object) -> T3ThinkingOption | None:
    if not isinstance(raw_options, list):
        return None
    candidates = [
        opt for raw in raw_options if (opt := _parse_thinking_candidate(raw)) is not None
    ]
    by_id = {candidate.option_id: candidate for candidate in candidates}
    for preferred_id in _PREFERRED_THINKING_OPTION_IDS:
        if preferred_id in by_id:
            return by_id[preferred_id]
    for candidate in candidates:
        if candidate.option_id.lower() in _NON_THINKING_OPTION_IDS:
            continue
        if {value.lower() for value in candidate.values} & _THINKING_VALUE_HINTS:
            return candidate
    return None


def _parse_provider_capability_models(raw_models: object) -> dict[str, T3CapabilityModel]:
    if not isinstance(raw_models, list):
        return {}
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
    return models


def _parse_t3_capabilities(data: dict[str, Any]) -> T3CapabilitiesMap:
    raw_providers = data.get("providers")
    if not isinstance(raw_providers, list):
        return {}
    result: T3CapabilitiesMap = {}
    for raw_provider in raw_providers:
        if not isinstance(raw_provider, dict):
            continue
        instance_id = str(raw_provider.get("providerInstanceId") or "").strip()
        if not instance_id:
            continue
        models = _parse_provider_capability_models(raw_provider.get("models"))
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
                parsed = parse_json_object(item["text"])
                if parsed:
                    return parsed
    return {}


def _resolve_capabilities_origin(base: Path) -> str:
    return (
        read_t3_runtime_origin(base)
        or (os.environ.get("MACHINA_T3_ORIGIN") or "").strip().rstrip("/")
    )


def _capabilities_cache_key(origin: str, userdata: Path) -> str:
    runtime_file = userdata / "server-runtime.json"
    settings_file = userdata / "settings.json"
    runtime_mtime = runtime_file.stat().st_mtime_ns if runtime_file.exists() else 0
    settings_mtime = settings_file.stat().st_mtime_ns if settings_file.exists() else 0
    return f"{origin}:{runtime_mtime}:{settings_mtime}"


def _fetch_capabilities_via_mcp(
    origin: str,
    t3_bin: str,
    *,
    requester: MCPRequestFn,
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
    timeout: int,
) -> T3CapabilitiesMap:
    token, issued_session_id, err = issue_t3_auth_session(
        t3_bin,
        scopes=("orchestration:read",),
        label="machina-t3-catalog",
        timeout=timeout,
        run_fn=run_fn,
    )
    if err or not token:
        return {}
    mcp_url = f"{origin}/mcp"
    base_headers = mcp_base_headers(token)
    mcp_session_id = ""
    result: T3CapabilitiesMap = {}
    try:
        init_status, mcp_session_id, session_headers = mcp_initialize_session(
            requester, mcp_url, base_headers, timeout=timeout
        )
        if init_status >= 400:
            return {}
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
        mcp_close_session(requester, mcp_url, base_headers, mcp_session_id, timeout=min(timeout, 5))
        revoke_t3_auth_session(t3_bin, issued_session_id, timeout=min(timeout, 5), run_fn=run_fn)
    return result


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
    origin = _resolve_capabilities_origin(base)
    if not origin:
        return {}

    use_cache = request_fn is None and which_fn is shutil.which and run_fn is subprocess.run
    cache_key = _capabilities_cache_key(origin, userdata) if use_cache else ""
    if use_cache:
        cached = _CAPABILITY_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < _CAPABILITY_CACHE_TTL_SECONDS:
            return cached[1]

    t3_bin = which_fn("t3")
    if not t3_bin:
        return {}

    result = _fetch_capabilities_via_mcp(
        origin,
        t3_bin,
        requester=request_fn or mcp_http_request,
        run_fn=run_fn,
        timeout=timeout,
    )
    if use_cache and result:
        _CAPABILITY_CACHE[cache_key] = (time.monotonic(), result)
    return result


def _load_manifest_dict(userdata: Path) -> dict[str, Any]:
    manifest_doc = _load_json(userdata / "model-manifest.json")
    nested = manifest_doc.get("manifest")
    if isinstance(nested, dict):
        return nested
    return manifest_doc if isinstance(manifest_doc, dict) else {}


def _resolve_provider_candidates(
    driver: str,
    order: list[str],
    current: list[str],
    labels: dict[str, str],
    opencode_cache: list[list[str] | None],
    *,
    which_fn: Callable[[str], str | None],
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
) -> list[str]:
    if driver == "opencode":
        if opencode_cache[0] is None:
            opencode_cache[0] = _opencode_cli_models(which_fn=which_fn, run_fn=run_fn)
        candidates = order + [s for s in opencode_cache[0] if s not in order]
    elif order:
        candidates = order + [s for s in current if s not in order]
    else:
        candidates = current
    return candidates or list(labels.keys())


def _build_model_options(
    ordered_slugs: list[str],
    labels: dict[str, str],
    model_caps: dict[str, T3CapabilityModel],
) -> tuple[T3ModelOption, ...]:
    options: list[T3ModelOption] = []
    for slug in ordered_slugs:
        cap = model_caps.get(slug)
        cap_label = cap.label if isinstance(cap, T3CapabilityModel) else ""
        thinking = cap.thinking if isinstance(cap, T3CapabilityModel) else None
        options.append(
            T3ModelOption(
                slug=slug,
                label=cap_label or labels.get(slug, slug),
                thinking_option_id=thinking.option_id if thinking is not None else "",
                thinking_values=thinking.values if thinking is not None else (),
                thinking_default=thinking.default if thinking is not None else "",
            )
        )
    return tuple(options)


def _collect_favorite_models(
    favorites: list[Any], instance_id: str, hidden: set[str]
) -> list[str]:
    result: list[str] = []
    for fav in favorites:
        if not isinstance(fav, dict):
            continue
        if str(fav.get("provider") or "") != instance_id:
            continue
        model = str(fav.get("model") or "").strip()
        if model and model not in hidden:
            result.append(model)
    return result


def _dedupe_visible_slugs(
    fav_models: list[str], candidates: list[str], hidden: set[str]
) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in (*fav_models, *candidates):
        slug = str(raw).strip()
        if slug and slug not in hidden and slug not in seen:
            seen.add(slug)
            ordered.append(slug)
    return ordered


def _non_hidden_list(items: Any, hidden: set[str]) -> list[str]:
    if not isinstance(items, list):
        return []
    return [str(x) for x in items if x and str(x) not in hidden]


def _build_provider_option(
    instance_id: str,
    raw_cfg: dict[str, Any],
    *,
    prefs: dict[str, Any],
    favorites: list[Any],
    capabilities: T3CapabilitiesMap,
    labels_by_driver: dict[str, dict[str, str]],
    current_by_driver: dict[str, Any],
    opencode_cache: list[list[str] | None],
    which_fn: Callable[[str], str | None],
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
) -> T3ProviderOption:
    driver = str(raw_cfg.get("driver") or instance_id)
    display_name = str(raw_cfg.get("displayName") or driver or instance_id)
    raw_pref = prefs.get(instance_id) or prefs.get(driver) or {}
    pref = raw_pref if isinstance(raw_pref, dict) else {}
    hidden = {str(x) for x in (pref.get("hiddenModels") or []) if x}
    order = _non_hidden_list(pref.get("modelOrder"), hidden)
    labels = labels_by_driver.get(driver, {})
    current = _non_hidden_list(current_by_driver.get(driver), hidden)
    candidates = _resolve_provider_candidates(
        driver, order, current, labels, opencode_cache, which_fn=which_fn, run_fn=run_fn
    )
    fav_models = _collect_favorite_models(favorites, instance_id, hidden)
    ordered = _dedupe_visible_slugs(fav_models, candidates, hidden)
    raw_caps = capabilities.get(str(instance_id))
    model_caps = raw_caps if isinstance(raw_caps, dict) else {}
    return T3ProviderOption(
        instance_id=str(instance_id),
        driver=driver,
        display_name=display_name,
        models=_build_model_options(ordered, labels, model_caps),
    )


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
    manifest = _load_manifest_dict(userdata)

    raw_caps = (
        capabilities_fn()
        if capabilities_fn is not None
        else load_t3_capabilities(base, which_fn=which_fn, run_fn=run_fn)
    )
    capabilities = raw_caps if isinstance(raw_caps, dict) else {}

    instances = settings.get("providerInstances")
    if not isinstance(instances, dict):
        return []
    prefs = settings.get("providerModelPreferences")
    prefs_map = prefs if isinstance(prefs, dict) else {}
    favorites = settings.get("favorites")
    fav_list = favorites if isinstance(favorites, list) else []
    labels_by_driver = _manifest_model_labels(manifest)
    raw_current = manifest.get("currentModels")
    current_by_driver = raw_current if isinstance(raw_current, dict) else {}

    opencode_cache: list[list[str] | None] = [None]
    catalog: list[T3ProviderOption] = []
    for instance_id, raw_cfg in instances.items():
        if not isinstance(raw_cfg, dict) or raw_cfg.get("enabled") is False:
            continue
        catalog.append(
            _build_provider_option(
                str(instance_id),
                raw_cfg,
                prefs=prefs_map,
                favorites=fav_list,
                capabilities=capabilities,
                labels_by_driver=labels_by_driver,
                current_by_driver=current_by_driver,
                opencode_cache=opencode_cache,
                which_fn=which_fn,
                run_fn=run_fn,
            )
        )
    return catalog

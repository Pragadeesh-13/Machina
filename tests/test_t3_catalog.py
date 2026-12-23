"""Tests for dynamic T3 Code provider/model discovery."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from machina.t3_catalog import (
    T3CapabilityModel,
    T3ThinkingOption,
    load_t3_capabilities,
    load_t3_catalog,
)


def _write_t3_home(home: Path) -> None:
    userdata = home / "userdata"
    userdata.mkdir(parents=True, exist_ok=True)
    settings = {
        "providerInstances": {
            "antigravity": {
                "driver": "antigravity",
                "displayName": "All models",
                "enabled": True,
            },
            "claudeAgent": {"driver": "claudeAgent", "enabled": False},
            "codex": {"driver": "codex", "displayName": "Goat"},
            "antigravity_2": {
                "driver": "antigravity",
                "displayName": "Hydrogen Only",
                "enabled": True,
            },
            "opencode": {"driver": "opencode", "displayName": "OpenCode", "enabled": True},
        },
        "providerModelPreferences": {
            "antigravity": {
                "hiddenModels": ["hidden-model"],
                "modelOrder": ["a-new", "a-old"],
            },
            "opencode": {"hiddenModels": ["bad-model"]},
        },
        "favorites": [{"provider": "opencode", "model": "m-fav"}],
    }
    manifest = {
        "manifest": {
            "providers": {
                "antigravity": {
                    "models": [
                        {"slug": "a-new", "name": "Antigravity New"},
                        {"slug": "a-old", "name": "Antigravity Old"},
                        {"slug": "hidden-model", "name": "Hidden"},
                        {"slug": "a-current", "name": "Antigravity Current"},
                    ]
                },
                "codex": {
                    "models": [
                        {"slug": "c-one", "name": "Codex One"},
                        {"slug": "c-two", "name": "Codex Two"},
                    ]
                },
            },
            "currentModels": {"antigravity": ["a-current"], "codex": ["c-one", "c-two"]},
        }
    }
    (userdata / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    (userdata / "model-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_catalog_discovers_enabled_instances_and_chosen_models(tmp_path: Path) -> None:
    _write_t3_home(tmp_path)

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        assert cmd[1:] == ["models"]
        return subprocess.CompletedProcess(
            cmd, 0, stdout="m-fav\nbad-model\nm-other\n", stderr=""
        )

    catalog = load_t3_catalog(
        tmp_path,
        which_fn=lambda name: "opencode" if name == "opencode" else None,
        run_fn=_fake_run,
    )
    by_id = {prov.instance_id: prov for prov in catalog}

    # Disabled providers are excluded; enabled instance order is preserved.
    assert list(by_id) == ["antigravity", "codex", "antigravity_2", "opencode"]
    assert "claudeAgent" not in by_id

    # antigravity: modelOrder first, manifest current models appended, hidden filtered.
    assert by_id["antigravity"].display_name == "All models"
    assert [m.slug for m in by_id["antigravity"].models] == ["a-new", "a-old", "a-current"]
    assert by_id["antigravity"].models[0].label == "Antigravity New"

    # codex: manifest current models when no preferences exist.
    assert by_id["codex"].display_name == "Goat"
    assert [m.slug for m in by_id["codex"].models] == ["c-one", "c-two"]

    # opencode: dynamically fetched via CLI, favorite first, hidden models removed.
    assert [m.slug for m in by_id["opencode"].models] == ["m-fav", "m-other"]


def test_catalog_attaches_dynamic_thinking_options_from_t3_capabilities(
    tmp_path: Path,
) -> None:
    _write_t3_home(tmp_path)

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        assert cmd[1:] == ["models"]
        return subprocess.CompletedProcess(
            cmd, 0, stdout="m-fav\nbad-model\nm-other\n", stderr=""
        )

    capabilities = {
        "antigravity": {
            "a-new": T3CapabilityModel(
                slug="a-new",
                label="Antigravity New (T3)",
                thinking=T3ThinkingOption(
                    option_id="thought_level",
                    values=("low", "medium", "high"),
                    default="medium",
                ),
            ),
            "a-old": T3CapabilityModel(
                slug="a-old",
                thinking=T3ThinkingOption(
                    option_id="thought_level",
                    values=("low", "high"),
                    default="high",
                ),
            ),
        },
        "opencode": {
            "m-fav": T3CapabilityModel(
                slug="m-fav",
                label="Favorite Model",
                thinking=T3ThinkingOption(
                    option_id="variant",
                    values=("t3:default", "low", "high", "max"),
                    default="t3:default",
                ),
            )
        },
    }
    catalog = load_t3_catalog(
        tmp_path,
        which_fn=lambda name: "opencode" if name == "opencode" else None,
        run_fn=_fake_run,
        capabilities_fn=lambda: capabilities,
    )
    by_id = {prov.instance_id: prov for prov in catalog}

    antigravity_models = {m.slug: m for m in by_id["antigravity"].models}
    assert antigravity_models["a-new"].label == "Antigravity New (T3)"
    assert antigravity_models["a-new"].thinking_option_id == "thought_level"
    assert antigravity_models["a-new"].thinking_values == ("low", "medium", "high")
    assert antigravity_models["a-new"].thinking_default == "medium"
    assert antigravity_models["a-old"].thinking_values == ("low", "high")
    assert antigravity_models["a-old"].thinking_default == "high"
    assert antigravity_models["a-current"].thinking_option_id == ""
    assert antigravity_models["a-current"].label == "Antigravity Current"

    opencode_models = {m.slug: m for m in by_id["opencode"].models}
    assert opencode_models["m-fav"].label == "Favorite Model"
    assert opencode_models["m-fav"].thinking_option_id == "variant"
    assert opencode_models["m-fav"].thinking_values == (
        "t3:default",
        "low",
        "high",
        "max",
    )
    assert opencode_models["m-other"].thinking_option_id == ""


def test_load_t3_capabilities_queries_mcp_and_revokes_temp_session(tmp_path: Path) -> None:
    userdata = tmp_path / "userdata"
    userdata.mkdir(parents=True, exist_ok=True)
    (userdata / "server-runtime.json").write_text(
        json.dumps({"origin": "http://127.0.0.1:3999"}), encoding="utf-8"
    )
    t3_calls: list[list[str]] = []
    http_calls: list[tuple[str, str, dict[str, str], dict[str, object] | None]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        t3_calls.append(list(cmd))
        if cmd[1:4] == ["auth", "session", "issue"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"token": "tok-123", "sessionId": "sess-1"}),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def _fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, object] | None = None,
        *,
        timeout: float = 10.0,
    ) -> tuple[int, dict[str, str], str]:
        del timeout
        http_calls.append((method, url, dict(headers), payload))
        if payload and payload.get("method") == "initialize":
            return 200, {"mcp-session-id": "mcp-sess-1"}, '{"jsonrpc":"2.0","id":1,"result":{}}'
        if payload and payload.get("method") == "notifications/initialized":
            return 202, {}, ""
        if payload and payload.get("method") == "tools/call":
            body = {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "structuredContent": {
                        "providers": [
                            {
                                "providerInstanceId": "opencode",
                                "models": [
                                    {
                                        "id": "opencode-go/deepseek-v4.1-flash",
                                        "label": "DeepSeek V4.1 Flash 1214",
                                        "options": [
                                            {
                                                "id": "variant",
                                                "values": ["t3:default", "low", "high", "max"],
                                                "default": "t3:default",
                                            },
                                            {
                                                "id": "fastMode",
                                                "values": [False, True],
                                            },
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                },
            }
            return 200, {}, json.dumps(body)
        return 204, {}, ""

    caps = load_t3_capabilities(
        tmp_path,
        which_fn=lambda name: "C:/fake/t3" if name == "t3" else None,
        run_fn=_fake_run,
        request_fn=_fake_request,
    )
    model = caps["opencode"]["opencode-go/deepseek-v4.1-flash"]
    assert model.label == "DeepSeek V4.1 Flash 1214"
    assert model.thinking == T3ThinkingOption(
        option_id="variant",
        values=("t3:default", "low", "high", "max"),
        default="t3:default",
    )

    issue_cmd = t3_calls[0]
    assert issue_cmd[:4] == ["C:/fake/t3", "auth", "session", "issue"]
    assert "mcp-client" in issue_cmd
    assert t3_calls[-1][:4] == ["C:/fake/t3", "auth", "session", "revoke"]
    assert t3_calls[-1][4] == "sess-1"
    assert http_calls[0][0] == "POST"
    assert http_calls[0][1] == "http://127.0.0.1:3999/mcp"
    assert http_calls[0][2]["Authorization"] == "Bearer tok-123"
    assert http_calls[1][2]["mcp-session-id"] == "mcp-sess-1"
    assert http_calls[-1][0] == "DELETE"
    assert http_calls[-1][2]["mcp-session-id"] == "mcp-sess-1"


def test_catalog_handles_missing_files(tmp_path: Path) -> None:
    assert load_t3_catalog(tmp_path) == []
    assert load_t3_capabilities(tmp_path) == {}

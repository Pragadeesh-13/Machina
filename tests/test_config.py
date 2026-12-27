"""Tests for `.machina/config.yaml` detection, loading, and saving."""

from pathlib import Path

import pytest

from machina.config import detect_repo_config, load_config, save_config


def test_detect_python_repo(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.docker.image == "machina-dev:latest"
    assert cfg.gates.test == "pytest"
    assert cfg.gates.holdout == "pytest /holdouts"
    assert cfg.docker.network == "none"


def test_detect_node_repo(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"name": "demo"}', encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.docker.image == "node:20-slim"
    assert cfg.gates.test == "npm test"


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    saved = save_config(tmp_path, cfg)
    assert saved == tmp_path / ".machina" / "config.yaml"

    loaded = load_config(tmp_path)
    assert loaded == cfg


def test_load_missing_config_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="machina init"):
        load_config(tmp_path)


def test_defaults_t3_provider_and_model_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.defaults.t3_provider is None
    assert cfg.defaults.t3_model is None

    cfg.defaults.t3_provider = "antigravity"
    cfg.defaults.t3_model = "gemini-4-neon"
    save_config(tmp_path, cfg)

    loaded = load_config(tmp_path)
    assert loaded.defaults.t3_provider == "antigravity"
    assert loaded.defaults.t3_model == "gemini-4-neon"

    loaded.defaults.t3_provider = None
    loaded.defaults.t3_model = None
    save_config(tmp_path, loaded)

    cleared = load_config(tmp_path)
    assert cleared.defaults.t3_provider is None
    assert cleared.defaults.t3_model is None


def test_defaults_t3_plan_and_exec_threads_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.defaults.t3_plan_thread_id is None
    assert cfg.defaults.t3_exec_thread_id is None

    cfg.defaults.t3_plan_thread_id = "plan-thread-1"
    cfg.defaults.t3_exec_thread_id = "exec-thread-2"
    save_config(tmp_path, cfg)

    loaded = load_config(tmp_path)
    assert loaded.defaults.t3_plan_thread_id == "plan-thread-1"
    assert loaded.defaults.t3_exec_thread_id == "exec-thread-2"

    loaded.defaults.t3_exec_thread_id = None
    save_config(tmp_path, loaded)

    partial = load_config(tmp_path)
    assert partial.defaults.t3_plan_thread_id == "plan-thread-1"
    assert partial.defaults.t3_exec_thread_id is None


def test_defaults_t3_ask_thread_id_roundtrip(tmp_path: Path) -> None:
    import yaml

    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.defaults.t3_ask_thread_id is None

    cfg.defaults.max_retries = 2
    cfg.defaults.max_parallel_tasks = 4
    cfg.defaults.base_branch = "develop"
    cfg.defaults.t3_provider = "antigravity"
    cfg.defaults.t3_model = "gemini-4-neon"
    cfg.defaults.t3_thought_level = "high"
    cfg.defaults.t3_plan_thread_id = "plan-1"
    cfg.defaults.t3_tester_thread_id = "tester-2"
    cfg.defaults.t3_exec_thread_id = "exec-3"
    cfg.defaults.t3_review_thread_id = "review-4"
    cfg.defaults.t3_ask_thread_id = "ask-thread-42"

    saved_path = save_config(tmp_path, cfg)
    raw = yaml.safe_load(saved_path.read_text(encoding="utf-8"))
    assert raw["defaults"]["t3_ask_thread_id"] == "ask-thread-42"

    loaded = load_config(tmp_path)
    assert loaded.defaults.t3_ask_thread_id == "ask-thread-42"
    assert loaded.defaults.max_retries == 2
    assert loaded.defaults.max_parallel_tasks == 4
    assert loaded.defaults.base_branch == "develop"
    assert loaded.defaults.t3_provider == "antigravity"
    assert loaded.defaults.t3_model == "gemini-4-neon"
    assert loaded.defaults.t3_thought_level == "high"
    assert loaded.defaults.t3_plan_thread_id == "plan-1"
    assert loaded.defaults.t3_tester_thread_id == "tester-2"
    assert loaded.defaults.t3_exec_thread_id == "exec-3"
    assert loaded.defaults.t3_review_thread_id == "review-4"

    loaded.defaults.t3_ask_thread_id = None
    save_config(tmp_path, loaded)

    cleared_raw = yaml.safe_load(saved_path.read_text(encoding="utf-8"))
    assert "t3_ask_thread_id" not in cleared_raw["defaults"]

    cleared = load_config(tmp_path)
    assert cleared.defaults.t3_ask_thread_id is None
    assert cleared.defaults.t3_plan_thread_id == "plan-1"
    assert cleared.defaults.t3_tester_thread_id == "tester-2"
    assert cleared.defaults.t3_exec_thread_id == "exec-3"
    assert cleared.defaults.t3_review_thread_id == "review-4"


def test_defaults_t3_ask_thread_id_legacy_and_null_yaml(tmp_path: Path) -> None:
    cfg_file = tmp_path / ".machina" / "config.yaml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)

    legacy_yaml = (
        "version: 1\n"
        "defaults:\n"
        "  max_retries: 1\n"
        "  max_parallel_tasks: 2\n"
        "  base_branch: main\n"
        "  t3_plan_thread_id: plan-legacy\n"
        "  t3_tester_thread_id: tester-legacy\n"
        "  t3_exec_thread_id: exec-legacy\n"
        "  t3_review_thread_id: review-legacy\n"
    )
    cfg_file.write_text(legacy_yaml, encoding="utf-8")

    loaded = load_config(tmp_path)
    assert loaded.defaults.t3_ask_thread_id is None
    assert loaded.defaults.t3_plan_thread_id == "plan-legacy"
    assert loaded.defaults.t3_tester_thread_id == "tester-legacy"
    assert loaded.defaults.t3_exec_thread_id == "exec-legacy"
    assert loaded.defaults.t3_review_thread_id == "review-legacy"

    cfg_file.write_text(legacy_yaml + "  t3_ask_thread_id: null\n", encoding="utf-8")
    loaded_null = load_config(tmp_path)
    assert loaded_null.defaults.t3_ask_thread_id is None
    assert loaded_null.defaults.t3_plan_thread_id == "plan-legacy"


def test_defaults_t3_thought_level_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.defaults.t3_thought_level is None

    cfg.defaults.t3_thought_level = "medium"
    save_config(tmp_path, cfg)

    loaded = load_config(tmp_path)
    assert loaded.defaults.t3_thought_level == "medium"

    loaded.defaults.t3_thought_level = "high"
    save_config(tmp_path, loaded)
    assert load_config(tmp_path).defaults.t3_thought_level == "high"

def test_defaults_max_parallel_tasks_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.defaults.max_parallel_tasks == 3

    cfg.defaults.max_parallel_tasks = 2
    save_config(tmp_path, cfg)
    assert load_config(tmp_path).defaults.max_parallel_tasks == 2


def test_run_mode_policy_single_source_of_truth(tmp_path: Path) -> None:
    from machina.models import (
        FAST_MODE_POLICY,
        NORMAL_MODE_POLICY,
        RunProfile,
        RunRecord,
        get_run_mode_policy,
    )

    normal_run = RunRecord(
        id="run-norm",
        title="Normal",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc",
        integration_branch="feat/normal",
    )
    fast_by_metric = normal_run.model_copy(
        update={"id": "run-fast-m", "baseline_metrics": {"mode": "fast"}}
    )
    fast_by_branch = normal_run.model_copy(
        update={"id": "run-fast-b", "integration_branch": "fast"}
    )

    assert get_run_mode_policy(normal_run) == NORMAL_MODE_POLICY
    assert get_run_mode_policy(None) == NORMAL_MODE_POLICY
    assert get_run_mode_policy(normal_run, fast_mode=True) == FAST_MODE_POLICY
    assert get_run_mode_policy(fast_by_metric) == FAST_MODE_POLICY
    assert get_run_mode_policy(fast_by_branch) == FAST_MODE_POLICY

    assert NORMAL_MODE_POLICY.lead_agent == "planner"
    assert NORMAL_MODE_POLICY.require_approval is True
    assert NORMAL_MODE_POLICY.show_agile_tabs is True
    assert NORMAL_MODE_POLICY.max_slop_passes == 2
    assert NORMAL_MODE_POLICY.plan_doc_files == ("contract.md", "stories.yaml", "tasks.yaml")

    assert FAST_MODE_POLICY.lead_agent == "beyonder"
    assert FAST_MODE_POLICY.require_approval is False
    assert FAST_MODE_POLICY.show_agile_tabs is False
    assert FAST_MODE_POLICY.emit_plan_ready_msg is False
    assert FAST_MODE_POLICY.max_slop_passes == 1
    assert FAST_MODE_POLICY.plan_doc_files == ("intent.md", "tasks.yaml")



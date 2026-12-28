"""T3 Code provider, model, thinking mode, demo video, and reusable thread pickers."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
from typing import Any

from rich.text import Text
from textual.containers import Vertical
from textual.widgets import Input, Static

from machina.config import detect_repo_config, load_config, save_config
from machina.repo_setup import ensure_t3_selection
from machina.t3_catalog import T3ProviderOption
from machina.tui.theme import (
    _T3_MODEL_SLOTS,
    _T3_PROVIDER_SLOTS,
    _T3_THOUGHT_SLOTS,
    _THINKING_OPTION_LABELS,
    _match_thinking_value,
    _model_brand_icon,
    _thinking_value_label,
    tui_attr,
)

_PICKER_OVERLAY_IDS: tuple[str, ...] = (
    "#provider-picker-box",
    "#model-picker-box",
    "#thought-picker-box",
    "#threads-picker-box",
    "#actions-menu-box",
)

_THREAD_ROLE_STATE_ATTRS: dict[str, tuple[str, str, str]] = {
    "plan": ("_t3_plan_thread_id", "t3_plan_thread_id", "Planning"),
    "tester": ("_t3_tester_thread_id", "t3_tester_thread_id", "Tester"),
    "exec": ("_t3_exec_thread_id", "t3_exec_thread_id", "Execution"),
    "review": ("_t3_review_thread_id", "t3_review_thread_id", "Beyonder"),
    "ask": ("_t3_ask_thread_id", "t3_ask_thread_id", "Ask"),
}


class T3PickersMixin:
    """Mixin managing T3 provider/model/thinking/thread selection overlays and persistence."""

    def _load_or_detect_config(self) -> Any:
        load_cfg = tui_attr("load_config", load_config)
        detect_cfg = tui_attr("detect_repo_config", detect_repo_config)
        try:
            return load_cfg(self.repo_path)
        except FileNotFoundError:
            return detect_cfg(self.repo_path)

    def _find_catalog_provider(self, provider: str) -> T3ProviderOption | None:
        if not self._t3_catalog or not provider:
            return None
        for prov in self._t3_catalog:
            if prov.instance_id == provider:
                return prov
        for prov in self._t3_catalog:
            if prov.driver == provider:
                return prov
        return None

    def _toggle_picker_overlay(self, target_id: str, *, before_open: Any = None) -> None:
        box = self.query_one(target_id, Vertical)
        if box.display:
            box.display = False
            return
        if self._slash_matches:
            self._hide_slash_menu()
        for overlay_id in _PICKER_OVERLAY_IDS:
            if overlay_id != target_id:
                with contextlib.suppress(Exception):
                    self.query_one(overlay_id, Vertical).display = False
        if before_open is not None:
            before_open()
        box.display = True

    def _resolve_initial_t3_model(self) -> tuple[str, str]:
        load_cfg = tui_attr("load_config", load_config)
        ensure_sel = tui_attr("ensure_t3_selection", ensure_t3_selection)
        env_prov = os.environ.get("MACHINA_T3_PROVIDER", "").strip()
        env_model = os.environ.get("MACHINA_T3_MODEL", "").strip()
        prior_prov = ""
        prior_model = ""
        with contextlib.suppress(Exception):
            prior_cfg = load_cfg(self.repo_path)
            prior_prov = (prior_cfg.defaults.t3_provider or "").strip()
            prior_model = (prior_cfg.defaults.t3_model or "").strip()
        with contextlib.suppress(Exception):
            resolved = ensure_sel(self.repo_path, self._t3_catalog)
            self._t3_selection_auto = not (env_prov or env_model or prior_prov or prior_model)
            return resolved
        cfg_prov = ""
        cfg_model = ""
        with contextlib.suppress(Exception):
            cfg = load_cfg(self.repo_path)
            cfg_prov = (cfg.defaults.t3_provider or "").strip()
            cfg_model = (cfg.defaults.t3_model or "").strip()
        self._t3_selection_auto = False
        return (env_prov or cfg_prov, env_model or cfg_model)

    def _resolve_initial_demo_video(self) -> bool:
        load_cfg = tui_attr("load_config", load_config)
        try:
            return bool(load_cfg(self.repo_path).demo.enabled)
        except Exception:  # noqa: BLE001
            return False

    def _sync_demo_video_widget(self) -> None:
        with contextlib.suppress(Exception):
            btn = self.query_one("#demo-video-btn", Static)
            txt = Text()
            if self._demo_video_enabled:
                txt.append("● ", style="#a6e3a1")
                txt.append("PR Video: ON", style="#a6e3a1")
            else:
                txt.append("○ ", style="#71717a")
                txt.append("PR Video: OFF", style="#71717a")
            btn.update(txt)

    def _toggle_demo_video(self) -> None:
        self._demo_video_enabled = not self._demo_video_enabled
        self._sync_demo_video_widget()
        state_label = "ON" if self._demo_video_enabled else "OFF"
        style = "#a6e3a1" if self._demo_video_enabled else "#a1a1aa"
        save_cfg = tui_attr("save_config", save_config)
        try:
            cfg = self._load_or_detect_config()
            cfg.demo.enabled = self._demo_video_enabled
            save_cfg(self.repo_path, cfg)
            self._show(Text(f"✓ PR video recording {state_label} (saved)", style=style), ttl=4.5)
        except Exception:  # noqa: BLE001
            self._show(Text(f"✓ PR video recording {state_label}", style=style), ttl=4.5)

    def _resolve_initial_t3_threads(self) -> tuple[str, str, str, str, str]:
        load_cfg = tui_attr("load_config", load_config)
        env_vals = [
            os.environ.get(f"MACHINA_T3_{role.upper()}_THREAD_ID", "").strip()
            for role in ("plan", "tester", "exec", "review", "ask")
        ]
        cfg_vals = ["", "", "", "", ""]
        with contextlib.suppress(Exception):
            cfg = load_cfg(self.repo_path)
            cfg_vals = [
                (getattr(cfg.defaults, f"t3_{role}_thread_id", None) or "").strip()
                for role in ("plan", "tester", "exec", "review", "ask")
            ]
        return tuple(e or c for e, c in zip(env_vals, cfg_vals, strict=True))  # type: ignore[return-value]

    def _resolve_selected_catalog_provider(self) -> T3ProviderOption | None:
        if not self._t3_catalog:
            return None
        if self._t3_provider:
            return self._find_catalog_provider(self._t3_provider)
        if self._t3_model:
            return next(
                (p for p in self._t3_catalog if any(m.slug == self._t3_model for m in p.models)),
                None,
            )
        return self._t3_catalog[0]

    @staticmethod
    def _find_thinking_model(prov: T3ProviderOption | None, model: str, *, fallback_first: bool) -> Any:
        if prov is None:
            return None
        target = next((m for m in prov.models if m.slug == model), None)
        if target is None and fallback_first and not model and prov.models:
            target = prov.models[0]
        if target is None or not target.thinking_option_id or not target.thinking_values:
            return None
        return target

    def _thinking_spec_for_selected_model(self) -> tuple[str, tuple[str, ...], str]:
        prov = self._resolve_selected_catalog_provider()
        target = self._find_thinking_model(prov, self._t3_model, fallback_first=True)
        if target is None:
            return "", (), ""
        return (target.thinking_option_id, target.thinking_values, target.thinking_default)

    def _load_thinking_spec(self) -> None:
        option_id, values, default = self._thinking_spec_for_selected_model()
        self._t3_thought_option_id = option_id
        self._t3_thought_values = values
        self._t3_thought_default = default

    def _normalize_thinking_selection(self, preferred: str) -> str:
        if not self._t3_thought_values:
            return ""
        for candidate in (preferred, self._t3_thought_default):
            matched = _match_thinking_value(self._t3_thought_values, candidate)
            if matched:
                return matched
        return self._t3_thought_values[0]

    def _resolve_initial_t3_thought_level(self) -> str:
        if not self._t3_thought_values:
            return ""
        env_level = os.environ.get("MACHINA_T3_THOUGHT_LEVEL", "").strip()
        if env_level:
            matched = _match_thinking_value(self._t3_thought_values, env_level)
            if matched:
                return matched
        load_cfg = tui_attr("load_config", load_config)
        with contextlib.suppress(Exception):
            cfg = load_cfg(self.repo_path)
            cfg_level = (cfg.defaults.t3_thought_level or "").strip()
            if cfg_level:
                matched = _match_thinking_value(self._t3_thought_values, cfg_level)
                if matched:
                    return matched
        return self._normalize_thinking_selection("")

    def _thought_picker_label(self) -> str:
        if not self._t3_thought_values or not self._t3_thought_level:
            return "Think: —"
        return f"Think: {_thinking_value_label(self._t3_thought_level)}"

    def _sync_thought_widgets(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#thought-picker-btn", Static).update(self._thought_picker_label())
        if self._t3_thought_values:
            source = _THINKING_OPTION_LABELS.get(
                self._t3_thought_option_id, self._t3_thought_option_id or "T3"
            )
            header = f"Thinking mode · {source}"
        else:
            header = "Thinking mode · none from T3"
        with contextlib.suppress(Exception):
            self.query_one("#thought-picker-header", Static).update(header)
        for idx in range(_T3_THOUGHT_SLOTS):
            with contextlib.suppress(Exception):
                opt = self.query_one(f"#thought-opt-{idx}", Static)
                if idx < len(self._t3_thought_values):
                    value = self._t3_thought_values[idx]
                    is_active = value == self._t3_thought_level
                    prefix = "✓ " if is_active else "  "
                    opt.update(f"{prefix}{_thinking_value_label(value)}")
                    opt.display = True
                    opt.set_class(is_active, "-selected")
                else:
                    opt.update("")
                    opt.display = False
                    opt.set_class(False, "-selected")

    def _thinking_dispatch_option(self, provider: str, model: str) -> tuple[str, str | None]:
        if not self._t3_catalog or not provider or not model:
            return "", None
        option = self._find_thinking_model(
            self._find_catalog_provider(provider), model, fallback_first=False
        )
        if option is None:
            return "", None
        candidates = [option.thinking_default]
        if provider == self._t3_provider and model == self._t3_model:
            candidates.insert(0, self._t3_thought_level)
        value = next(
            (m for cand in candidates if (m := _match_thinking_value(option.thinking_values, cand))),
            option.thinking_values[0],
        )
        return option.thinking_option_id, value or None

    def _toggle_actions_menu(self) -> None:
        self._toggle_picker_overlay("#actions-menu-box")

    def _toggle_thought_picker(self) -> None:
        self._toggle_picker_overlay("#thought-picker-box", before_open=self._sync_thought_widgets)

    def _live_reusable_threads(self) -> list[tuple[str, str]]:
        return [
            (label, tid)
            for label, tid in (
                ("Plan", self._t3_plan_thread_id),
                ("Exec", self._t3_exec_thread_id),
            )
            if tid
        ]

    def _apply_t3_thought_level(self, level: str) -> None:
        matched = _match_thinking_value(self._t3_thought_values, level)
        if not matched:
            if not self._t3_thought_values:
                msg = "No thinking modes reported by T3 for this model."
            else:
                choices = ", ".join(_thinking_value_label(v) for v in self._t3_thought_values)
                msg = f"Thinking mode must be one of: {choices}."
            self._show(Text(msg, style="#f38ba8"))
            return
        self._t3_thought_level = matched
        self._sync_thought_widgets()
        self.query_one("#thought-picker-box", Vertical).display = False
        display = _thinking_value_label(matched)
        saved_ok = self._save_t3_thought_level_config(matched)
        live_threads = self._live_reusable_threads()
        if saved_ok and live_threads and self._t3_provider and self._t3_model:
            names = " & ".join(label for label, _ in live_threads)
            self._show(
                Text(
                    f"✓ Thinking mode set to {display} (saved)\n"
                    f"↻ Context handoff: applying thinking mode {display} to "
                    f"{names} thread(s) — takes effect after the current turn if busy.",
                    style="#c4b5fd",
                ),
                ttl=6.5,
            )
            with contextlib.suppress(Exception):
                self.run_worker(
                    self._configure_t3_threads_for_model(self._t3_provider, self._t3_model),
                    exclusive=False,
                )
        else:
            suffix = " (saved)" if saved_ok else ""
            self._show(Text(f"✓ Thinking mode set to {display}{suffix}", style="#a6e3a1"), ttl=4.5)
        self._update_sidebar()

    def _save_t3_thought_level_config(self, matched: str) -> bool:
        save_cfg = tui_attr("save_config", save_config)
        try:
            cfg = self._load_or_detect_config()
            cfg.defaults.t3_thought_level = matched
            save_cfg(self.repo_path, cfg)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _threads_picker_label(self) -> str:
        saved = sum(
            int(bool(getattr(self, attr)))
            for attr, _, _ in _THREAD_ROLE_STATE_ATTRS.values()
        )
        return "Threads: new" if saved == 0 else f"Threads {saved}/5"

    def _toggle_threads_picker(self) -> None:
        self._toggle_picker_overlay("#threads-picker-box", before_open=self._sync_thread_widgets)

    def _sync_thread_widgets(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#ho-thread", Input).value = self._t3_exec_thread_id
        for role, (attr, _, _) in _THREAD_ROLE_STATE_ATTRS.items():
            with contextlib.suppress(Exception):
                self.query_one(f"#tp-{role}-input", Input).value = getattr(self, attr)
        with contextlib.suppress(Exception):
            self.query_one("#threads-picker-btn", Static).update(self._threads_picker_label())
        with contextlib.suppress(Exception):
            self._update_agent_thread_status()

    def _persist_t3_thread(self, role: str, thread_id: str | None) -> bool:
        clean = (thread_id or "").strip() or None
        if clean and clean.lower() in ("new", "fresh", "clear", "reset"):
            clean = None
        state_attr, cfg_attr, _ = _THREAD_ROLE_STATE_ATTRS.get(
            role, _THREAD_ROLE_STATE_ATTRS["exec"]
        )
        setattr(self, state_attr, clean or "")
        self._sync_thread_widgets()
        with contextlib.suppress(Exception):
            self._update_sidebar()
        save_cfg = tui_attr("save_config", save_config)
        try:
            cfg = self._load_or_detect_config()
            setattr(cfg.defaults, cfg_attr, clean)
            save_cfg(self.repo_path, cfg)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _apply_t3_thread(self, role: str, thread_id: str | None) -> None:
        clean = (thread_id or "").strip() or None
        if clean and clean.lower() in ("new", "fresh", "clear", "reset"):
            clean = None
        saved = self._persist_t3_thread(role, clean)
        _, _, label = _THREAD_ROLE_STATE_ATTRS.get(role, _THREAD_ROLE_STATE_ATTRS["exec"])
        if clean:
            suffix = " (saved)" if saved else ""
            self._show(Text(f"✓ {label} thread set to {clean}{suffix}", style="#a6e3a1"))
        else:
            noun = "ask" if role == "ask" else "run"
            self._show(
                Text(f"✓ {label} thread cleared — next {noun} starts a fresh thread.", style="#a6e3a1")
            )

    def _format_threads_status(self) -> Text:
        txt = Text()
        txt.append("Reusable T3 Code threads\n", style="bold #c4b5fd")
        for label, tid, noun in (
            ("plan ", self._t3_plan_thread_id, "plan"),
            ("exec ", self._t3_exec_thread_id, "run"),
            ("ask  ", self._t3_ask_thread_id, "ask"),
        ):
            txt.append(f"  {label}: ", style="#71717a")
            txt.append(
                tid or f"(none — next {noun} starts fresh)",
                style="#f4f4f5" if tid else "#71717a",
            )
            txt.append("\n")
        txt.append(
            "\nUsage: /threads plan <id|new|clear>  |  /threads exec <id|new|clear>  |  "
            "/threads ask <id|new|clear>  |  /threads clear",
            style="#71717a",
        )
        return txt

    def _selected_provider_option(self) -> T3ProviderOption | None:
        if not self._t3_catalog:
            return None
        return self._find_catalog_provider(self._t3_provider) or self._t3_catalog[0]

    def _provider_picker_label(self) -> Text:
        txt = Text()
        if self._t3_provider:
            prov = next(
                (p for p in self._t3_catalog if p.instance_id == self._t3_provider),
                None,
            )
            label = prov.display_name if prov is not None else self._t3_provider
            txt.append("Provider: ", style="#a1a1aa")
            txt.append(label)
            return txt
        txt.append("Provider: pick…")
        return txt

    def _model_picker_label(self) -> Text:
        txt = Text()
        if self._t3_model:
            glyph, color = _model_brand_icon(self._t3_model, self._t3_provider)
            txt.append(f"{glyph} ", style=f"bold {color}")
            txt.append(f"Model: {self._t3_model}")
            return txt
        txt.append("Model: pick…")
        return txt

    def _sync_provider_option_slots(self) -> None:
        for idx in range(_T3_PROVIDER_SLOTS):
            opt = self.query_one(f"#provider-opt-{idx}", Static)
            if idx < len(self._t3_catalog):
                prov = self._t3_catalog[idx]
                is_active = self._t3_provider in (prov.instance_id, prov.driver)
                line = Text()
                line.append("✓ " if is_active else "  ", style="#a6e3a1" if is_active else "#71717a")
                line.append(prov.display_name, style="#f4f4f5" if is_active else "#e4e4e7")
                line.append(f" · {prov.instance_id}", style="#71717a")
                line.append(f"  ({len(prov.models)})", style="#52525b")
                opt.update(line)
                opt.display = True
                opt.set_class(is_active, "-selected")
            else:
                opt.update("")
                opt.display = False
                opt.set_class(False, "-selected")

    def _sync_model_option_slots(self) -> None:
        for idx in range(_T3_MODEL_SLOTS):
            opt = self.query_one(f"#model-opt-{idx}", Static)
            if idx < len(self._visible_model_options):
                prov, model = self._visible_model_options[idx]
                is_active = (
                    self._t3_provider in (prov.instance_id, prov.driver)
                    and self._t3_model == model.slug
                )
                glyph, color = _model_brand_icon(model.slug, prov.driver or prov.instance_id)
                line = Text()
                line.append("✓ " if is_active else "  ", style="#a6e3a1" if is_active else "#71717a")
                line.append(f"{glyph} ", style=f"bold {color}")
                if model.label != model.slug:
                    line.append(model.label, style="#f4f4f5" if is_active else "#e4e4e7")
                    line.append(f" · {model.slug}", style="#71717a")
                else:
                    line.append(model.slug, style="#f4f4f5" if is_active else "#e4e4e7")
                opt.update(line)
                opt.display = True
                opt.set_class(is_active, "-selected")
            else:
                opt.update("")
                opt.display = False
                opt.set_class(False, "-selected")

    def _sync_model_widgets(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#ho-provider", Input).value = self._t3_provider
            self.query_one("#ho-model", Input).value = self._t3_model
            self.query_one("#provider-picker-btn", Static).update(self._provider_picker_label())
            self.query_one("#model-picker-btn", Static).update(self._model_picker_label())
            self._sync_provider_option_slots()

            active_prov = self._selected_provider_option()
            self._visible_model_options = (
                [(active_prov, model) for model in active_prov.models]
                if active_prov is not None
                else []
            )
            header_txt = (
                f"Models · {active_prov.display_name} ({active_prov.instance_id})"
                if active_prov is not None
                else "Select model"
            )
            self.query_one("#model-picker-header", Static).update(header_txt)
            self._sync_model_option_slots()

    def _toggle_provider_picker(self) -> None:
        self._toggle_picker_overlay("#provider-picker-box", before_open=self._sync_model_widgets)

    def _toggle_model_picker(self) -> None:
        self._toggle_picker_overlay("#model-picker-box", before_open=self._sync_model_widgets)

    def _apply_t3_provider(self, instance_id: str) -> None:
        clean = (instance_id or "").strip()
        prov = next((p for p in self._t3_catalog if p.instance_id == clean), None)
        if prov is None:
            self._apply_t3_model(clean, self._t3_model)
            self.query_one("#provider-picker-box", Vertical).display = False
            return
        chosen = self._t3_model
        if not chosen or all(model.slug != chosen for model in prov.models):
            chosen = prov.models[0].slug if prov.models else ""
        self._apply_t3_model(prov.instance_id, chosen)

    def _clear_saved_t3_model_config(self) -> None:
        load_cfg = tui_attr("load_config", load_config)
        save_cfg = tui_attr("save_config", save_config)
        try:
            cfg = load_cfg(self.repo_path)
            cfg.defaults.t3_provider = None
            cfg.defaults.t3_model = None
            cfg.defaults.t3_thought_level = None
            save_cfg(self.repo_path, cfg)
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Cleared model (save failed: {exc})", style="#f9e2af"))
            return
        self._show(Text("✓ Cleared saved T3 Code model.", style="#a6e3a1"))

    def _save_t3_model_config(self, clean_prov: str, clean_model: str) -> bool:
        save_cfg = tui_attr("save_config", save_config)
        try:
            cfg = self._load_or_detect_config()
            cfg.defaults.t3_provider = clean_prov
            cfg.defaults.t3_model = clean_model
            cfg.defaults.t3_thought_level = self._t3_thought_level or None
            save_cfg(self.repo_path, cfg)
            return True
        except Exception as exc:  # noqa: BLE001
            self._show(
                Text(
                    f"Model set to {clean_prov} / {clean_model} (save failed: {exc})",
                    style="#f9e2af",
                )
            )
            return False

    def _apply_t3_model(self, provider: str | None, model: str | None) -> None:
        clean_prov = (provider or "").strip()
        clean_model = (model or "").strip()
        self._t3_provider = clean_prov
        self._t3_model = clean_model
        self._load_thinking_spec()
        self._t3_thought_level = self._normalize_thinking_selection(self._t3_thought_level)
        self._sync_model_widgets()
        self._sync_thought_widgets()
        self.query_one("#provider-picker-box", Vertical).display = False
        self.query_one("#model-picker-box", Vertical).display = False

        if not (clean_prov and clean_model):
            self._clear_saved_t3_model_config()
            self._update_sidebar()
            return

        saved_ok = self._save_t3_model_config(clean_prov, clean_model)
        think_note = (
            f" · thinking {_thinking_value_label(self._t3_thought_level)}"
            if self._t3_thought_level
            else ""
        )
        live_threads = self._live_reusable_threads()
        if saved_ok and live_threads:
            names = " & ".join(lbl for lbl, _ in live_threads)
            self._show(
                Text(
                    f"✓ Model set to {clean_prov} / {clean_model} (saved)\n"
                    f"↻ Context handoff: switching {names} thread(s) to "
                    f"{clean_prov} / {clean_model}{think_note} — "
                    "takes effect after the current turn if busy.",
                    style="#c4b5fd",
                ),
                ttl=6.5,
            )
            with contextlib.suppress(Exception):
                self.run_worker(
                    self._configure_t3_threads_for_model(clean_prov, clean_model),
                    exclusive=False,
                )
        elif saved_ok:
            self._show(
                Text(f"✓ Model set to {clean_prov} / {clean_model}{think_note} (saved)", style="#a6e3a1")
            )
        self._update_sidebar()

    @staticmethod
    def _configure_single_t3_thread(
        subproc_mod: Any,
        t3_bin: str,
        tid: str,
        provider: str,
        model: str,
        option_id: str,
        option_value: str,
    ) -> tuple[bool, str]:
        cmd = [t3_bin, "thread", "configure", tid, "--provider", provider, "--model", model]
        if option_id and option_value:
            cmd.extend(["--option", f"{option_id}={option_value}"])
        cmd.append("--json")
        run_kw = {
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "check": False,
            "timeout": 15,
        }
        try:
            proc = subproc_mod.run(cmd, **run_kw)
            detail = (proc.stderr or proc.stdout or "").strip()
            if (
                proc.returncode != 0
                and "--option" in cmd
                and any(tok in detail.lower() for tok in ("unknown option", "rejected options"))
            ):
                idx = cmd.index("--option")
                proc = subproc_mod.run([*cmd[:idx], *cmd[idx + 2 :]], **run_kw)
                detail = (proc.stderr or proc.stdout or "").strip()
            return proc.returncode == 0, detail[:160]
        except (OSError, subproc_mod.SubprocessError) as exc:
            return False, str(exc)[:160]

    async def _configure_t3_threads_for_model(self, provider: str, model: str) -> None:
        """Apply the selected provider/model/thinking mode to existing Plan & Exec T3 threads."""
        shutil_mod = tui_attr("shutil", shutil)
        subproc_mod = tui_attr("subprocess", subprocess)
        live_threads = self._live_reusable_threads()
        if not live_threads:
            return
        t3_bin = shutil_mod.which("t3")
        if not t3_bin:
            self._show(
                Text(
                    "Model saved, but `t3` CLI is not on PATH — existing threads were not updated.",
                    style="#f9e2af",
                ),
                ttl=6.0,
            )
            return

        option_id = (self._t3_thought_option_id or "").strip()
        option_value = _match_thinking_value(
            self._t3_thought_values, self._t3_thought_level or ""
        )
        if not option_id or not option_value:
            option_id, option_value = "", ""

        def _configure() -> list[tuple[str, bool, str]]:
            return [
                (
                    label,
                    *self._configure_single_t3_thread(
                        subproc_mod, t3_bin, tid, provider, model, option_id, option_value
                    ),
                )
                for label, tid in live_threads
            ]

        results = await asyncio.to_thread(_configure)
        ok_labels = [label for label, ok, _ in results if ok]
        failed = [(label, detail) for label, ok, detail in results if not ok]
        if ok_labels:
            joined = " & ".join(ok_labels)
            self._show(
                Text(
                    f"✓ Context handoff ready — {joined} thread(s) now use "
                    f"{provider} / {model} (current turn finishes on the old model).",
                    style="#a6e3a1",
                ),
                ttl=6.5,
            )
        elif failed:
            label, detail = failed[0]
            self._show(
                Text(
                    f"Could not switch {label} thread to {provider} / {model}: {detail or 'unknown error'}",
                    style="#f9e2af",
                ),
                ttl=6.5,
            )

    def _handle_threads_picker_click(self, wid: str) -> bool:
        if wid == "tp-clear-both":
            for role in self._THREAD_ROLES:
                self._persist_t3_thread(role, None)
            self._show(
                Text("✓ Cleared all 5 saved threads — next runs start fresh.", style="#a6e3a1")
            )
            return True
        if wid == "tp-close":
            self.query_one("#threads-picker-box", Vertical).display = False
            return True
        for role in self._THREAD_ROLES:
            if wid == f"tp-{role}-save":
                val = self.query_one(f"#tp-{role}-input", Input).value.strip()
                self._apply_t3_thread(role, val or None)
                return True
            if wid == f"tp-{role}-new":
                self._apply_t3_thread(role, None)
                return True
            if wid == f"tp-{role}-input":
                return True
        return False

    def _handle_picker_option_click(self, wid: str) -> bool:
        if (idx := self._parse_indexed_widget_id(wid, "thought-opt-")) is not None:
            if 0 <= idx < len(self._t3_thought_values):
                self._apply_t3_thought_level(self._t3_thought_values[idx])
            return True
        if (idx := self._parse_indexed_widget_id(wid, "provider-opt-")) is not None:
            if 0 <= idx < len(self._t3_catalog):
                self._apply_t3_provider(self._t3_catalog[idx].instance_id)
            return True
        if (idx := self._parse_indexed_widget_id(wid, "model-opt-")) is not None:
            if 0 <= idx < len(self._visible_model_options):
                prov, model = self._visible_model_options[idx]
                self._apply_t3_model(prov.instance_id, model.slug)
            return True
        return False

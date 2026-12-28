"""Live Sixel PR video preview controller mixin."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from textual.widgets import Static

from machina.config import demos_dir
from machina.models import RunRecord
from machina.sixel_preview import (
    LIVE_PREVIEW_FILENAME,
    compute_preview_box_size,
    detect_sixel_support,
    load_live_preview_frame,
)
from machina.tui.theme import tui_attr
from machina.tui.widgets import _SixelLivePreview


class LivePreviewMixin:
    """Mixin coordinating native Sixel live video preview frames during PR recording."""

    def _is_recording_active(self, run: RunRecord | None) -> bool:
        if run is None or self._is_completed_run(run):
            return False
        ind = self._activity_indicator(run)
        return bool(ind is not None and ind[1] == "#fbbf24")

    def _preview_board_width(
        self,
        total_width: int | None = None,
        total_height: int | None = None,
    ) -> int:
        compute_box = tui_attr("compute_preview_box_size", compute_preview_box_size)
        with contextlib.suppress(Exception):
            stream = self.query_one("#stream")
            board = self.query_one("#live-board")
            if total_width is not None:
                sidebar = self.query_one("#sidebar")
                sb_w = (sidebar.size.width or 29) if sidebar.display else 0
                chrome = sb_w + 9 if sidebar.display else 9
                est_stream_w = max(24, int(total_width) - chrome)
                est_rows = compute_box(est_stream_w - 6)[1]
                eff_h = total_height if total_height is not None else self.size.height
                will_scroll = (est_rows + 18) > max(1, int(eff_h) - 8)
                vbar = 2 if will_scroll else 0
                return max(24, est_stream_w - vbar - 4)
            if board.size.width > 0:
                if stream.show_vertical_scrollbar:
                    effective_w = min(board.size.width, max(24, stream.size.width - 2))
                    return max(24, effective_w - 4)
                return max(24, board.size.width - 4)
        return max(24, (total_width or self.size.width) - 42)

    def _should_show_live_preview(self, active: RunRecord | None) -> bool:
        return bool(
            active is not None
            and self.active_tab == "overview"
            and not self._new_run_page
            and not self._ask_session_active
            and self._is_recording_active(active)
            and self._live_preview_frame is not None
            and not self._live_preview_error
        )

    def _resize_live_video_preview(
        self,
        *,
        total_width: int | None = None,
        total_height: int | None = None,
    ) -> None:
        if self._live_preview_frame is None or self.active_tab != "overview":
            return
        compute_box = tui_attr("compute_preview_box_size", compute_preview_box_size)
        cols, rows = compute_box(self._preview_board_width(total_width, total_height))
        if (cols, rows) == self._live_preview_size:
            return
        self._live_preview_size = (cols, rows)
        with contextlib.suppress(Exception):
            self.query_one("#live-video-preview", _SixelLivePreview).set_box_size(cols, rows)

    def _hide_preview_tail_widgets(self) -> bool:
        """Clear and hide both the Sixel preview widget and the board tail static."""
        changed = False
        with contextlib.suppress(Exception):
            preview = self.query_one("#live-video-preview", _SixelLivePreview)
            if preview.clear_frame():
                changed = True
            preview.display = False
        with contextlib.suppress(Exception):
            tail = self.query_one("#live-board-tail", Static)
            if tail.display:
                changed = True
            tail.update("")
            tail.display = False
        return changed

    def _clear_live_video_preview(self) -> bool:
        had_state = any(
            (
                self._live_preview_mtime_ns is not None,
                self._live_preview_frame is not None,
                self._live_preview_cap is not None,
                self._live_preview_error is not None,
                self._live_preview_size is not None,
                self._live_preview_run_id is not None,
            )
        )
        self._live_preview_mtime_ns = None
        self._live_preview_frame = None
        self._live_preview_cap = None
        self._live_preview_error = None
        self._live_preview_size = None
        self._live_preview_run_id = None
        return self._hide_preview_tail_widgets() or had_state

    def _hide_preview_widgets_keep_error(self, error_msg: str) -> bool:
        changed = self._live_preview_error != error_msg
        self._live_preview_error = error_msg
        self._live_preview_frame = None
        self._live_preview_mtime_ns = None
        self._live_preview_size = None
        return self._hide_preview_tail_widgets() or changed

    def _preview_eligible(self, active: RunRecord | None) -> bool:
        return bool(
            active is not None
            and self.active_tab == "overview"
            and not self._new_run_page
            and not self._ask_session_active
            and self._is_recording_active(active)
        )

    def _apply_live_preview_frame(self, frame: object) -> None:
        compute_box = tui_attr("compute_preview_box_size", compute_preview_box_size)
        cols, rows = compute_box(self._preview_board_width())
        preview = self.query_one("#live-video-preview", _SixelLivePreview)
        if (cols, rows) != self._live_preview_size:
            self._live_preview_size = (cols, rows)
            preview.set_box_size(cols, rows)
        preview.set_frame(frame)  # type: ignore[arg-type]
        if preview.render_error:
            if self._hide_preview_widgets_keep_error(preview.render_error):
                self._render_live_board(force=True)
            return

        first_frame = self._live_preview_frame is None or not preview.display
        self._live_preview_mtime_ns = frame.mtime_ns  # type: ignore[attr-defined]
        self._live_preview_frame = frame  # type: ignore[assignment]
        self._live_preview_error = None
        preview.display = True
        if first_frame:
            self._render_live_board(force=True)

            def _after_first_frame() -> None:
                self._resize_live_video_preview()
                with contextlib.suppress(Exception):
                    self.query_one("#live-video-preview", _SixelLivePreview).scroll_visible(
                        animate=False
                    )

            self.call_after_refresh(_after_first_frame)

    async def _sync_live_video_preview(self, active: RunRecord | None) -> None:
        if not self._preview_eligible(active):
            if self._clear_live_video_preview():
                self._render_live_board(force=True)
            return
        assert active is not None

        if self._live_preview_run_id != active.id:
            self._clear_live_video_preview()
            self._live_preview_run_id = active.id

        if self._live_preview_cap is None:
            detect_fn = tui_attr("detect_sixel_support", detect_sixel_support)
            checker = self._injected_sixel_capability_checker or detect_fn
            self._live_preview_cap = checker()

        if not self._live_preview_cap.supported:
            if self._hide_preview_widgets_keep_error(self._live_preview_cap.reason):
                self._render_live_board(force=True)
            return

        demos_dir_fn = tui_attr("demos_dir", demos_dir)
        load_frame_fn = tui_attr("load_live_preview_frame", load_live_preview_frame)
        preview_path = (
            demos_dir_fn(Path(active.repo_path or self.repo_path), active.id)
            / LIVE_PREVIEW_FILENAME
        )
        frame = await asyncio.to_thread(
            load_frame_fn,
            preview_path,
            last_mtime_ns=self._live_preview_mtime_ns,
        )
        if frame is None or not self.is_mounted or self.active_tab != "overview":
            return
        self._apply_live_preview_frame(frame)

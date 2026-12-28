"""Custom Textual widgets and terminal input/mouse compatibility shims."""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import Any

from rich.console import RenderableType
from rich.text import Text
from textual import events
from textual.message import Message
from textual.widget import Widget
from textual.widgets import TextArea

from machina.attachments import extract_pasted_image_paths
from machina.sixel_preview import LivePreviewFrame


class _PromptInput(TextArea):
    """Self-expanding multi-line prompt composer (1 line -> grows up to 6 lines, then scrolls).

    - ``Enter`` submits the prompt (via ``_PromptInput.Submitted``).
    - ``Shift+Enter`` / ``Ctrl+J`` inserts a newline.
    - Multi-line pastes stay natively inline inside the box and expand it automatically.
    - Exposes ``.value``, ``.cursor_position``, ``.action_submit()``, ``.expand_pasted()``, and
      ``.clear_pasted()`` for seamless compatibility with Machina handlers and tests.
    """

    class Submitted(Message):
        def __init__(self, input_widget: _PromptInput, value: str) -> None:
            self.input = input_widget
            self.value = value
            super().__init__()

    class ImagePasteRequested(Message):
        def __init__(self, input_widget: _PromptInput, paths: list[Path] | None = None) -> None:
            self.input = input_widget
            self.paths = paths
            super().__init__()

    def __init__(
        self,
        *,
        placeholder: str = "",
        id: str | None = None,
        select_on_focus: bool = False,
        **kwargs: Any,
    ) -> None:
        del select_on_focus
        super().__init__(
            "",
            placeholder=placeholder,
            soft_wrap=True,
            compact=True,
            show_line_numbers=False,
            highlight_cursor_line=False,
            tab_behavior="focus",
            id=id,
            **kwargs,
        )

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, val: str) -> None:
        self.load_text(val or "")
        self.move_cursor(self.document.end)
        self._sync_height()

    @property
    def cursor_position(self) -> int:
        return len(self.text)

    @cursor_position.setter
    def cursor_position(self, pos: int) -> None:
        text = self.text
        clamped = max(0, min(len(text), int(pos)))
        prefix = text[:clamped]
        row = prefix.count("\n")
        col = len(prefix.rsplit("\n", 1)[-1])
        self.move_cursor((row, col))

    def _sync_height(self) -> None:
        avail_w = max(20, (self.content_size.width or self.size.width or 80) - 1)
        lines = (self.text or "").split("\n")
        wrapped = sum(max(1, (len(ln) + avail_w - 1) // avail_w) for ln in lines)
        target_h = max(1, min(6, wrapped))
        self.styles.height = target_h

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            await self.action_submit()
            return
        if event.key in ("shift+enter", "ctrl+j"):
            event.prevent_default()
            event.stop()
            self.insert("\n")
            self._sync_height()
            return
        if event.key == "ctrl+v":
            event.prevent_default()
            event.stop()
            self.post_message(self.ImagePasteRequested(self, paths=None))
            return
        await super()._on_key(event)

    def _on_paste(self, event: events.Paste) -> None:
        raw = event.text or ""
        if not raw:
            event.prevent_default()
            event.stop()
            self.post_message(self.ImagePasteRequested(self, paths=None))
            return
        base_dir: Path | None = None
        with contextlib.suppress(Exception):
            candidate = getattr(self.app, "repo_path", None)
            if isinstance(candidate, Path):
                base_dir = candidate
        matched = extract_pasted_image_paths(raw, base_dir=base_dir)
        if matched:
            event.prevent_default()
            event.stop()
            self.post_message(self.ImagePasteRequested(self, paths=matched))
            return
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
        self.insert(normalized)
        self._sync_height()
        event.prevent_default()
        event.stop()

    def on_resize(self) -> None:
        self._sync_height()

    async def action_submit(self) -> None:
        self.post_message(self.Submitted(self, self.text))

    def expand_pasted(self, text: str | None = None) -> str:
        return self.text if text is None else text

    def clear_pasted(self) -> None:
        self._sync_height()


class _SixelLivePreview(Widget):
    """Strict native Sixel live PR video preview widget (no half-block fallback)."""

    DEFAULT_CSS = """
    _SixelLivePreview {
        display: none;
        margin: 1 0 0 2;
        background: #08070c;
    }
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self._frame: LivePreviewFrame | None = None
        self._box_size: tuple[int, int] = (64, 18)
        self._sixel_widget: Any = None
        self._render_error: str | None = None

    @property
    def frame(self) -> LivePreviewFrame | None:
        return self._frame

    @property
    def box_size(self) -> tuple[int, int]:
        return self._box_size

    @property
    def render_error(self) -> str | None:
        return self._render_error

    def set_box_size(self, cols: int, rows: int) -> bool:
        target = (max(1, int(cols)), max(1, int(rows)))
        if target == self._box_size and self.styles.width is not None:
            return False
        self._box_size = target
        self.styles.width = target[0]
        self.styles.height = target[1]
        if self._sixel_widget is not None:
            self._sixel_widget.styles.width = target[0]
            self._sixel_widget.styles.height = target[1]
        return True

    def _open_pillow_image(self, png_bytes: bytes) -> Any:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as img:
            img.load()
            return img.copy()

    def _mount_sixel_image(self, frame: LivePreviewFrame) -> None:
        from textual_image.widget import SixelImage

        pil_img = self._open_pillow_image(frame.png_bytes)
        if self._sixel_widget is not None:
            self._sixel_widget.image = pil_img
            return
        widget = SixelImage(pil_img)
        widget.styles.width = self._box_size[0]
        widget.styles.height = self._box_size[1]
        self._sixel_widget = widget
        if self.is_mounted:
            self.mount(widget)

    def set_frame(self, frame: LivePreviewFrame) -> bool:
        """Render a validated PNG frame strictly via native Sixel."""
        if self._frame is not None and self._frame.mtime_ns == frame.mtime_ns:
            return False
        self._frame = frame
        self._render_error = None
        try:
            self._mount_sixel_image(frame)
        except ImportError as exc:
            self._render_error = (
                f"Missing required Sixel dependency ({exc}). "
                "Install Pillow and textual-image (half-block fallback is disabled)."
            )
        except Exception as exc:  # noqa: BLE001
            self._render_error = f"Sixel preview render failed: {exc}"
        self.refresh()
        return True

    def clear_frame(self) -> bool:
        """Clear cached frame and remove any mounted Sixel image to avoid ghosting."""
        had_state = (
            self._frame is not None
            or self._sixel_widget is not None
            or self._render_error is not None
            or bool(self.display)
        )
        self._frame = None
        self._render_error = None
        if self._sixel_widget is not None:
            with contextlib.suppress(Exception):
                self._sixel_widget.remove()
            self._sixel_widget = None
        if had_state:
            self.refresh()
        return had_state

    def render(self) -> RenderableType:
        # Strict Sixel mode: never render half-block, quadrant, ASCII, or Braille art.
        return Text("")


def _dispatch_webdriver_chunk(
    driver: Any,
    byte_stream: Any,
    parser: Any,
    decode: Any,
    data: bytes,
) -> None:
    """Feed a single raw chunk from WebDriver into the XTerm parser."""
    for packet_type, payload in byte_stream.feed(data):
        if packet_type != "D":
            driver._on_meta(packet_type, payload)
            continue
        for ev in parser.feed(decode(payload)):
            driver.process_message(ev)


def _run_patched_webdriver_input_thread(driver: Any, wd_mod: Any, parser_cls: Any) -> None:
    """Pump WebDriver input through a daemon queue so bare Esc flushes within ~20ms."""
    import queue
    import threading
    from codecs import getincrementaldecoder

    input_reader = driver._input_reader
    parser = parser_cls(debug=driver._debug)
    decode = getincrementaldecoder("utf-8")().decode
    byte_stream = wd_mod.ByteStream()
    chunks: queue.Queue[bytes | None] = queue.Queue()

    def _pump() -> None:
        try:
            for raw in input_reader:
                chunks.put(raw)
        finally:
            chunks.put(None)

    threading.Thread(target=_pump, daemon=True).start()
    try:
        while True:
            try:
                data = chunks.get(timeout=0.02)
            except queue.Empty:
                data = b""
            if data is None:
                break
            if data:
                _dispatch_webdriver_chunk(driver, byte_stream, parser, decode, data)
            for ev in parser.tick():
                driver.process_message(ev)
    except wd_mod._ExitInput:
        pass
    except Exception:  # noqa: BLE001
        import traceback

        wd_mod.log(traceback.format_exc())
    finally:
        input_reader.close()


def _install_windows_webdriver_esc_fix() -> None:
    """Fix Textual WebDriver single-tap Esc hang on Windows.

    On Windows, ``InputReader`` blocks in ``os.read`` ignoring ``timeout``, so
    ``XTermParser.tick()`` never runs after a lone ``0x1b`` byte until another
    key arrives. Pumping ``InputReader`` through a daemon thread + timed
    ``queue.Queue.get(timeout=0.02)`` keeps ``XTermParser`` single-threaded and
    flushes bare ``Esc`` within ~20ms.
    """
    if sys.platform != "win32":
        return
    if "web_driver" not in os.environ.get("TEXTUAL_DRIVER", ""):
        return
    from textual._xterm_parser import XTermParser
    from textual.drivers import web_driver as _wd

    if getattr(_wd.WebDriver.run_input_thread, "_machina_esc_fixed", False):
        return

    def _patched_run_input_thread(self: Any) -> None:
        _run_patched_webdriver_input_thread(self, _wd, XTermParser)

    _patched_run_input_thread._machina_esc_fixed = True  # type: ignore[attr-defined]
    _wd.WebDriver.run_input_thread = _patched_run_input_thread  # type: ignore[method-assign]


def _install_t3_terminal_mouse_fix() -> None:
    """Keep Textual in SGR cell mouse mode (``?1006h``) inside T3 Code's terminal.

    T3 Code's embedded Ghostty terminal advertises mode 2048 (in-band window
    resize), which causes Textual's ``LinuxDriver`` to enable mode 1016
    (SGR-Pixels) and scale incoming mouse coordinates by cell pixel dimensions.
    Disabling 2048/1016 keeps both sides on standard SGR cell coordinates so
    clicks hit the right widgets.
    """
    if os.environ.get("TERM_PROGRAM") != "t3code":
        return
    from textual import constants as _textual_constants

    _textual_constants.SMOOTH_SCROLL = False  # type: ignore[misc]
    if sys.platform == "win32":
        return
    from textual.drivers import linux_driver as _ld

    if getattr(_ld.LinuxDriver._query_in_band_window_resize, "_machina_t3_fixed", False):
        return

    def _noop_query_2048(self: Any) -> None:
        return

    def _noop_enable_mouse_pixels(self: Any) -> None:
        return

    _noop_query_2048._machina_t3_fixed = True  # type: ignore[attr-defined]
    _ld.LinuxDriver._query_in_band_window_resize = _noop_query_2048  # type: ignore[method-assign]
    _ld.LinuxDriver._enable_mouse_pixels = _noop_enable_mouse_pixels  # type: ignore[method-assign]

"""Pure-stdlib helpers for normalizing, validating, and formatting attached photo paths."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote, urlparse

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".bmp",
        ".heic",
        ".heif",
        ".tiff",
        ".tif",
    }
)

_ESCAPED_DELIMITERS: tuple[tuple[str, str], ...] = (
    (r"\ ", " "),
    (r"\(", "("),
    (r"\)", ")"),
    (r"\'", "'"),
    (r'\"', '"'),
)


def normalize_image_path(raw: str, *, base_dir: Path | None = None) -> str:
    """Normalize a raw user-supplied image path string."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1]
    if s.startswith("file://"):
        parsed = urlparse(s)
        s = unquote(parsed.path)
    for escaped, unescaped in _ESCAPED_DELIMITERS:
        s = s.replace(escaped, unescaped)
    if not s:
        return ""
    p = Path(s).expanduser()
    if not str(p):
        return ""
    if not p.is_absolute() and base_dir is not None:
        return str((base_dir / p).resolve())
    return str(p)


def is_probably_image_path(raw: str) -> bool:
    """Return True if the normalized string looks like an image file path."""
    norm = normalize_image_path(raw)
    if not norm:
        return False
    return Path(norm).suffix.lower() in IMAGE_EXTENSIONS


def validate_image_path(raw: str, *, base_dir: Path | None = None) -> Path:
    """Normalize and validate that `raw` points to an existing supported image file."""
    norm = normalize_image_path(raw, base_dir=base_dir)
    if not norm:
        raise ValueError("Image path cannot be empty.")
    candidate = Path(norm)
    if not candidate.exists():
        raise ValueError(f"Image file not found: {candidate}")
    if not candidate.is_file():
        raise ValueError(f"Image path is not a regular file: {candidate}")
    suffix = candidate.suffix.lower()
    if suffix not in IMAGE_EXTENSIONS:
        supported = ", ".join(sorted(IMAGE_EXTENSIONS))
        raise ValueError(
            f"Unsupported image extension '{suffix or '(none)'}' for {candidate.name}. "
            f"Supported: {supported}"
        )
    return candidate.resolve()


def dedupe_attachments(existing: list[Path], new_path: Path) -> list[Path]:
    """Return a new list preserving order, appending `new_path` if not already present."""
    resolved = new_path.resolve()
    resolved_str = str(resolved)
    result = list(existing)
    if not any(str(p.resolve()) == resolved_str for p in result):
        result.append(resolved)
    return result


def remove_attachment(
    existing: list[Path],
    selector: str | None = None,
    *,
    base_dir: Path | None = None,
) -> list[Path]:
    """Remove matching attachment(s) by all/clear, 1-based index, basename, or path selector."""
    raw_sel = (selector or "").strip()
    if not raw_sel or raw_sel.lower() in ("all", "clear"):
        return []
    if raw_sel.isdigit():
        idx = int(raw_sel) - 1
        if 0 <= idx < len(existing):
            return [p for i, p in enumerate(existing) if i != idx]
        raise ValueError(f"Attachment index out of range: {raw_sel} (1..{len(existing)})")
    norm_sel = normalize_image_path(raw_sel, base_dir=base_dir)
    norm_resolved: str | None = None
    if norm_sel:
        try:
            norm_resolved = str(Path(norm_sel).resolve())
        except OSError:
            norm_resolved = None
    for idx, p in enumerate(existing):
        if (
            (norm_sel and p.name == norm_sel)
            or p.name == raw_sel
            or (norm_resolved is not None and str(p.resolve()) == norm_resolved)
        ):
            return [item for i, item in enumerate(existing) if i != idx]
    raise ValueError(f"Attachment not found: {raw_sel}")


def format_intent_with_attachments(intent: str, attachments: Sequence[Path | str]) -> str:
    """Append an 'Attached images:' section when attachments are present."""
    base = intent.strip()
    if not attachments:
        return base
    lines = "\n".join(f"- {path}" for path in attachments)
    return f"{base}\n\nAttached images:\n{lines}"


def save_clipboard_image(temp_dir: Path | None = None) -> Path | None:
    """Save raw clipboard image data to a temporary PNG file and return its path.

    Best-effort cross-platform helper: tries Pillow's ImageGrab first if available,
    then falls back to platform clipboard utilities (PowerShell on Windows,
    pngpaste on macOS, wl-paste/xclip on Linux). Returns None when no image is
    present on the clipboard or extraction is unavailable.
    """
    target_dir = Path(temp_dir) if temp_dir is not None else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix="machina-paste-", suffix=".png", dir=str(target_dir))
    tmp_path = Path(raw_tmp)

    def _cleanup() -> None:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    try:
        import os

        os.close(fd)
    except OSError:
        pass

    # 1. Try Pillow ImageGrab if installed (supports Windows/macOS/some Linux setups).
    try:
        from PIL import Image, ImageGrab  # type: ignore[import-not-found]

        grabbed = ImageGrab.grabclipboard()
        if isinstance(grabbed, Image.Image):
            grabbed.save(tmp_path, format="PNG")
            if tmp_path.exists() and tmp_path.stat().st_size > 0:
                return tmp_path.resolve()
        elif isinstance(grabbed, list) and grabbed:
            _cleanup()
            first = Path(str(grabbed[0]))
            if first.exists() and first.is_file() and first.suffix.lower() in IMAGE_EXTENSIONS:
                return first.resolve()
            return None
    except Exception:  # noqa: BLE001, S110
        pass

    # 2. Platform CLI fallbacks.
    try:
        if sys.platform == "win32":
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Add-Type -AssemblyName System.Drawing; "
                "$img = [System.Windows.Forms.Clipboard]::GetImage(); "
                f"if ($null -ne $img) {{ $img.Save('{str(tmp_path).replace(chr(39), chr(39)*2)}', "
                "[System.Drawing.Imaging.ImageFormat]::Png); exit 0 }}; exit 1"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                return tmp_path.resolve()
        elif sys.platform == "darwin":
            if shutil.which("pngpaste"):
                proc = subprocess.run(
                    ["pngpaste", str(tmp_path)],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                    return tmp_path.resolve()
        else:
            if shutil.which("wl-paste"):
                proc = subprocess.run(
                    ["wl-paste", "--no-newline", "--type", "image/png"],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    tmp_path.write_bytes(proc.stdout)
                    return tmp_path.resolve()
            if shutil.which("xclip"):
                proc = subprocess.run(
                    ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    tmp_path.write_bytes(proc.stdout)
                    return tmp_path.resolve()
    except (OSError, subprocess.SubprocessError):
        pass

    _cleanup()
    return None

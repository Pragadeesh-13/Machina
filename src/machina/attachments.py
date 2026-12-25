"""Pure-stdlib helpers for normalizing, validating, and formatting attached photo paths."""

from __future__ import annotations

import os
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
        raw_uri_path = unquote(parsed.path)
        raw_netloc = unquote(parsed.netloc)
        if raw_netloc and raw_netloc.lower() != "localhost":
            if not raw_uri_path:
                s = raw_netloc
            elif len(raw_netloc) == 2 and raw_netloc[1] == ":":
                s = f"{raw_netloc}{raw_uri_path}"
            else:
                s = f"//{raw_netloc}{raw_uri_path}"
        else:
            s = raw_uri_path
        if os.name == "nt" and len(s) >= 3 and s[0] == "/" and s[2] == ":":
            s = s[1:]
    is_existing_native_win = False
    if os.name == "nt" and ((len(s) >= 3 and s[1] == ":" and s[2] == "\\") or s.startswith("\\\\")):
        try:
            is_existing_native_win = Path(s).exists()
        except OSError:
            is_existing_native_win = False
    if not is_existing_native_win:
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
    norm_no_base = normalize_image_path(raw_sel, base_dir=None)
    norm_name = Path(norm_no_base).name if norm_no_base else ""
    norm_resolved: str | None = None
    if norm_sel:
        try:
            norm_resolved = str(Path(norm_sel).resolve())
        except OSError:
            norm_resolved = None
    for idx, p in enumerate(existing):
        if (
            (norm_sel and p.name == norm_sel)
            or (norm_name and p.name == norm_name)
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

"""Pure-stdlib helpers for normalizing, validating, and formatting attached photo paths."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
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


def extract_pasted_image_paths(raw: str, *, base_dir: Path | None = None) -> list[Path]:
    """Extract validated, deduplicated image paths from a pasted string (all-or-nothing)."""
    if not raw:
        return []
    lines = [
        line for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n") if line.strip()
    ]
    if not lines:
        return []
    result: list[Path] = []
    for line in lines:
        try:
            validated = validate_image_path(line, base_dir=base_dir)
        except (ValueError, OSError):
            return []
        result = dedupe_attachments(result, validated)
    return result


def save_clipboard_image(data: bytes, dest_dir: Path, *, ext: str = ".png") -> Path:
    """Persist raw clipboard image bytes content-addressed under `dest_dir`."""
    if not data:
        raise ValueError("Clipboard image data cannot be empty.")
    raw_ext = ext.strip().lower()
    norm_ext = (raw_ext if raw_ext.startswith(".") else f".{raw_ext}") if raw_ext else ""
    if norm_ext not in IMAGE_EXTENSIONS:
        supported = ", ".join(sorted(IMAGE_EXTENSIONS))
        raise ValueError(
            f"Unsupported image extension '{norm_ext or '(none)'}'. Supported: {supported}"
        )
    dest_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()[:12]
    target = (dest_dir / f"pasted-{digest}{norm_ext}").resolve()
    if not target.exists():
        target.write_bytes(data)
    return target


def _run_clipboard_cmd(
    runner: Callable[..., subprocess.CompletedProcess[bytes]],
    args: list[str],
    timeout: float,
) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return runner(args, capture_output=True, check=False, timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _save_stdout_image(
    res: subprocess.CompletedProcess[bytes] | None,
    dest_dir: Path,
    *,
    ext: str = ".png",
) -> list[Path]:
    if res is not None and res.returncode == 0 and res.stdout and res.stdout.strip():
        return [save_clipboard_image(res.stdout, dest_dir, ext=ext)]
    return []


def _save_tempfile_image(
    res: subprocess.CompletedProcess[bytes] | None,
    tmp_path: Path,
    dest_dir: Path,
    *,
    ext: str,
) -> list[Path]:
    if res is None or res.returncode != 0 or not tmp_path.is_file():
        return []
    data = tmp_path.read_bytes()
    return [save_clipboard_image(data, dest_dir, ext=ext)] if data else []


def _parse_file_drop_paths(stdout: bytes) -> list[Path]:
    text = stdout.decode("utf-8", errors="replace")
    dropped: list[Path] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            continue
        try:
            validated = validate_image_path(line)
        except (ValueError, OSError):
            continue
        dropped = dedupe_attachments(dropped, validated)
    return dropped


def _read_windows_clipboard_images(
    dest_dir: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    locate: Callable[[str], str | None],
    timeout: float,
) -> list[Path]:
    ps = locate("powershell") or locate("pwsh")
    if not ps:
        return []
    drop_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$files = [System.Windows.Forms.Clipboard]::GetFileDropList(); "
        'if ($files) { $files -join "`n" }'
    )
    drop_res = _run_clipboard_cmd(
        run,
        [ps, "-NoProfile", "-NonInteractive", "-STA", "-Command", drop_script],
        timeout,
    )
    if drop_res is not None and drop_res.returncode == 0 and drop_res.stdout:
        dropped = _parse_file_drop_paths(drop_res.stdout)
        if dropped:
            return dropped

    img_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "$img = [System.Windows.Forms.Clipboard]::GetImage(); "
        "if ($img -ne $null) { "
        "$ms = New-Object System.IO.MemoryStream; "
        "$img.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png); "
        "$out = [Console]::OpenStandardOutput(); "
        "$bytes = $ms.ToArray(); "
        "$out.Write($bytes, 0, $bytes.Length); "
        "$ms.Dispose(); $img.Dispose() }"
    )
    img_res = _run_clipboard_cmd(
        run,
        [ps, "-NoProfile", "-NonInteractive", "-STA", "-Command", img_script],
        timeout,
    )
    return _save_stdout_image(img_res, dest_dir, ext=".png")


def _read_osascript_image(
    osascript: str,
    dest_dir: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    timeout: float,
) -> list[Path]:
    with tempfile.TemporaryDirectory() as tmp_dir:
        for clip_class, ext in (("PNGf", ".png"), ("TIFF", ".tiff")):
            tmp_img = Path(tmp_dir) / f"clipboard{ext}"
            escaped_path = str(tmp_img).replace("\\", "\\\\").replace('"', '\\"')
            script = (
                f'set theFile to open for access (POSIX file "{escaped_path}") '
                "with write permission\n"
                "try\n"
                f"    set imgData to the clipboard as «class {clip_class}»\n"
                "    set eof of theFile to 0\n"
                "    write imgData to theFile\n"
                "    close access theFile\n"
                "on error errMsg\n"
                "    close access theFile\n"
                "    error errMsg\n"
                "end try"
            )
            res = _run_clipboard_cmd(run, [osascript, "-e", script], timeout)
            saved = _save_tempfile_image(res, tmp_img, dest_dir, ext=ext)
            if saved:
                return saved
    return []


def _read_macos_clipboard_images(
    dest_dir: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    locate: Callable[[str], str | None],
    timeout: float,
) -> list[Path]:
    pngpaste = locate("pngpaste")
    if pngpaste:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_png = Path(tmp_dir) / "clipboard.png"
            res = _run_clipboard_cmd(run, [pngpaste, str(tmp_png)], timeout)
            return _save_tempfile_image(res, tmp_png, dest_dir, ext=".png")

    osascript = locate("osascript")
    if not osascript:
        return []
    return _read_osascript_image(osascript, dest_dir, run, timeout)


def _read_posix_clipboard_images(
    dest_dir: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
    locate: Callable[[str], str | None],
    timeout: float,
) -> list[Path]:
    wl_paste = locate("wl-paste")
    if wl_paste:
        res = _run_clipboard_cmd(run, [wl_paste, "--type", "image/png"], timeout)
        return _save_stdout_image(res, dest_dir, ext=".png")

    xclip = locate("xclip")
    if not xclip:
        return []
    res = _run_clipboard_cmd(
        run,
        [xclip, "-selection", "clipboard", "-t", "image/png", "-o"],
        timeout,
    )
    return _save_stdout_image(res, dest_dir, ext=".png")


def read_clipboard_image_paths(
    dest_dir: Path,
    *,
    platform: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
    which: Callable[[str], str | None] | None = None,
    timeout: float = 5.0,
) -> list[Path]:
    """Read image file drop paths or raw image bytes from the OS clipboard."""
    plat = sys.platform if platform is None else platform
    run = subprocess.run if runner is None else runner
    locate = shutil.which if which is None else which
    try:
        if plat.startswith("win") or plat == "win32":
            return _read_windows_clipboard_images(dest_dir, run, locate, timeout)
        if plat == "darwin":
            return _read_macos_clipboard_images(dest_dir, run, locate, timeout)
        return _read_posix_clipboard_images(dest_dir, run, locate, timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return []

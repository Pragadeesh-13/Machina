"""Unit tests for pure-stdlib photo path attachment helpers."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

from machina.attachments import (
    IMAGE_EXTENSIONS,
    dedupe_attachments,
    extract_pasted_image_paths,
    format_intent_with_attachments,
    is_probably_image_path,
    normalize_image_path,
    read_clipboard_image_paths,
    remove_attachment,
    save_clipboard_image,
    validate_image_path,
)


def test_image_extensions_contains_expected_lowercase_formats() -> None:
    expected = {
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
    assert IMAGE_EXTENSIONS == expected
    assert isinstance(IMAGE_EXTENSIONS, frozenset)


def test_normalize_image_path_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert normalize_image_path("   ") == ""
    assert normalize_image_path('""') == ""
    assert normalize_image_path("''") == ""

    assert normalize_image_path("  '/tmp/a b.png'  ") == str(Path("/tmp/a b.png"))
    assert normalize_image_path('  "/tmp/a b.jpg"  ') == str(Path("/tmp/a b.jpg"))
    assert normalize_image_path(r"/tmp/my\ photo\ \(1\).png") == str(Path("/tmp/my photo (1).png"))
    assert normalize_image_path(r"/tmp/it\'s\ \"fine\".webp") == str(Path('/tmp/it\'s "fine".webp'))

    uri = f"file://{quote('/tmp/my photo 1.png')}"
    assert normalize_image_path(uri) == str(Path("/tmp/my photo 1.png"))

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    assert normalize_image_path("~/shot.png") == str(fake_home / "shot.png")

    rel = normalize_image_path("sub/pic.png", base_dir=tmp_path)
    assert rel == str((tmp_path / "sub" / "pic.png").resolve())
    assert normalize_image_path("sub/pic.png") == str(Path("sub/pic.png"))


def test_is_probably_image_path() -> None:
    assert is_probably_image_path("/tmp/photo.png") is True
    assert is_probably_image_path('"/tmp/photo.JPG"') is True
    assert is_probably_image_path("file:///tmp/my%20pic.webp") is True
    assert is_probably_image_path("   ") is False
    assert is_probably_image_path("/tmp/notes.txt") is False
    assert is_probably_image_path("/tmp/no_extension") is False


def test_validate_image_path_accepts_valid_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spaced = tmp_path / "my photo (1).png"
    spaced.write_bytes(b"png")
    expected = spaced.resolve()

    assert validate_image_path(str(spaced)) == expected
    assert validate_image_path(f'"{spaced}"') == expected
    assert validate_image_path(f"'{spaced}'") == expected
    assert validate_image_path("my photo (1).png", base_dir=tmp_path) == expected
    escaped = str(spaced).replace(" ", r"\ ").replace("(", r"\(").replace(")", r"\)")
    assert validate_image_path(escaped) == expected
    uri = f"file://{quote(str(spaced))}"
    assert validate_image_path(uri) == expected
    upper = tmp_path / "CAPS.JPG"
    upper.write_bytes(b"jpg")
    assert validate_image_path(str(upper)) == upper.resolve()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert validate_image_path("~/my photo (1).png") == expected


def test_validate_image_path_rejects_invalid_inputs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="empty"):
        validate_image_path("   ")

    with pytest.raises(ValueError, match="not found"):
        validate_image_path(str(tmp_path / "missing.png"))

    subdir = tmp_path / "folder.png"
    subdir.mkdir()
    with pytest.raises(ValueError, match="not a regular file"):
        validate_image_path(str(subdir))

    txt = tmp_path / "notes.txt"
    txt.write_text("hello")
    with pytest.raises(ValueError, match="Unsupported image extension"):
        validate_image_path(str(txt))


def test_dedupe_and_remove_attachments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p1 = tmp_path / "first.png"
    p2 = tmp_path / "second.jpg"
    p3 = tmp_path / "third.webp"
    spaced = tmp_path / "my shot (1).png"
    for p in (p1, p2, p3, spaced):
        p.write_bytes(b"img")

    items = dedupe_attachments([], p1)
    items = dedupe_attachments(items, p1)
    symlink = tmp_path / "first_link.png"
    try:
        symlink.symlink_to(p1)
    except OSError:
        pass
    else:
        items = dedupe_attachments(items, symlink)
    items = dedupe_attachments(items, p2)
    items = dedupe_attachments(items, p3)
    items = dedupe_attachments(items, spaced)
    assert items == [p1.resolve(), p2.resolve(), p3.resolve(), spaced.resolve()]

    after_idx = remove_attachment(items, "2")
    assert after_idx == [p1.resolve(), p3.resolve(), spaced.resolve()]

    after_name = remove_attachment(items, "first.png")
    assert after_name == [p2.resolve(), p3.resolve(), spaced.resolve()]
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    assert remove_attachment(items, "first.png", base_dir=other_dir) == after_name

    assert remove_attachment(items, "'first.png'") == after_name
    assert remove_attachment(items, '"first.png"', base_dir=tmp_path) == after_name
    assert remove_attachment(items, f'"{p2}"') == [
        p1.resolve(),
        p3.resolve(),
        spaced.resolve(),
    ]

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert remove_attachment(items, "~/second.jpg") == [
        p1.resolve(),
        p3.resolve(),
        spaced.resolve(),
    ]

    uri = f"file://{quote(str(spaced))}"
    assert remove_attachment(items, uri) == [p1.resolve(), p2.resolve(), p3.resolve()]
    escaped = str(spaced).replace(" ", r"\ ").replace("(", r"\(").replace(")", r"\)")
    assert remove_attachment(items, escaped) == [p1.resolve(), p2.resolve(), p3.resolve()]

    assert remove_attachment(items, "third.webp", base_dir=tmp_path) == [
        p1.resolve(),
        p2.resolve(),
        spaced.resolve(),
    ]
    if symlink.exists():
        assert remove_attachment(items, str(symlink)) == [p2.resolve(), p3.resolve(), spaced.resolve()]

    after_path = remove_attachment(items, str(p3.resolve()))
    assert after_path == [p1.resolve(), p2.resolve(), spaced.resolve()]

    assert remove_attachment(items, None) == []
    assert remove_attachment(items, "") == []
    assert remove_attachment(items, "   ") == []
    assert remove_attachment(items, "all") == []
    assert remove_attachment(items, "CLEAR") == []

    with pytest.raises(ValueError, match="out of range"):
        remove_attachment(items, "0")
    with pytest.raises(ValueError, match="out of range"):
        remove_attachment(items, "99")
    with pytest.raises(ValueError, match="not found"):
        remove_attachment(items, "nonexistent.png")
    with pytest.raises(ValueError, match="not found"):
        remove_attachment(items, '""')


def test_format_intent_with_attachments(tmp_path: Path) -> None:
    assert format_intent_with_attachments("  Build dashboard  ", []) == "Build dashboard"
    p1 = tmp_path / "ui.png"
    p2 = tmp_path / "err.jpg"
    formatted = format_intent_with_attachments("  Fix layout  ", [p1, str(p2)])
    assert formatted == f"Fix layout\n\nAttached images:\n- {p1}\n- {p2}"


def test_extract_pasted_image_paths_empty_and_whitespace() -> None:
    assert extract_pasted_image_paths("") == []
    assert extract_pasted_image_paths("   ") == []
    assert extract_pasted_image_paths("\r\n\n") == []
    assert extract_pasted_image_paths("\r   \r\n\t\n") == []


def test_extract_pasted_image_paths_single_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spaced = tmp_path / "my photo (1).png"
    spaced.write_bytes(b"png")
    expected = spaced.resolve()

    assert extract_pasted_image_paths(str(spaced)) == [expected]
    assert extract_pasted_image_paths(f"'{spaced}'") == [expected]
    assert extract_pasted_image_paths(f'"{spaced}"') == [expected]
    escaped = str(spaced).replace(" ", r"\ ").replace("(", r"\(").replace(")", r"\)")
    assert extract_pasted_image_paths(escaped) == [expected]
    assert extract_pasted_image_paths(f"file://{quote(str(spaced))}") == [expected]
    assert extract_pasted_image_paths("my photo (1).png", base_dir=tmp_path) == [expected]

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert extract_pasted_image_paths("~/my photo (1).png") == [expected]


def test_extract_pasted_image_paths_multiple_and_dedupe(tmp_path: Path) -> None:
    p1 = tmp_path / "first.png"
    p2 = tmp_path / "second.jpg"
    p1.write_bytes(b"1")
    p2.write_bytes(b"2")

    raw_crlf = f"\r\n{p1}\r\n\r\n'{p2}'\r\n{p1}\r\n"
    assert extract_pasted_image_paths(raw_crlf) == [p1.resolve(), p2.resolve()]

    raw_cr = f"{p2}\r{p1}\r{p2}"
    assert extract_pasted_image_paths(raw_cr) == [p2.resolve(), p1.resolve()]

    raw_lf = f"{p1}\n   \n{p2}\n"
    assert extract_pasted_image_paths(raw_lf) == [p1.resolve(), p2.resolve()]


def test_extract_pasted_image_paths_all_or_nothing(tmp_path: Path) -> None:
    valid = tmp_path / "shot.png"
    valid.write_bytes(b"png")
    txt = tmp_path / "notes.txt"
    txt.write_text("notes")
    subdir = tmp_path / "dir.png"
    subdir.mkdir()

    assert extract_pasted_image_paths(f"{valid}\nFix this") == []
    assert extract_pasted_image_paths(f"{valid}\n{tmp_path / 'missing.png'}") == []
    assert extract_pasted_image_paths(f"{valid}\n{txt}") == []
    assert extract_pasted_image_paths(str(tmp_path / "missing.png")) == []
    assert extract_pasted_image_paths(str(txt)) == []
    assert extract_pasted_image_paths(str(subdir)) == []
    assert extract_pasted_image_paths("https://example.com/image.png") == []
    assert extract_pasted_image_paths("Build HR dashboard\n- Add sidebar") == []


def test_save_clipboard_image_validation(tmp_path: Path) -> None:
    dest = tmp_path / "attachments"
    with pytest.raises(ValueError, match="Clipboard image data cannot be empty"):
        save_clipboard_image(b"", dest)
    assert not dest.exists()

    for bad_ext in (".txt", "", "   ", ".", "pdf"):
        with pytest.raises(ValueError, match="Unsupported image extension"):
            save_clipboard_image(b"\x89PNGdata", dest, ext=bad_ext)
    assert not dest.exists()


def test_save_clipboard_image_normalizes_and_deduplicates(tmp_path: Path) -> None:
    data = b"\x89PNG\r\n\x1a\nfake-bytes"
    digest = hashlib.sha256(data).hexdigest()[:12]
    dest = tmp_path / "nested" / "attachments"

    first = save_clipboard_image(data, dest, ext="PNG")
    assert first == (dest / f"pasted-{digest}.png").resolve()
    assert first.exists()
    assert first.read_bytes() == data
    mtime_first = first.stat().st_mtime_ns

    second = save_clipboard_image(data, dest, ext=".PNG")
    assert second == first
    assert second.stat().st_mtime_ns == mtime_first
    assert len(list(dest.iterdir())) == 1

    jpg_path = save_clipboard_image(b"other-bytes", dest, ext=" JPG ")
    assert jpg_path.suffix == ".jpg"
    assert jpg_path != first
    assert len(list(dest.iterdir())) == 2


def test_read_clipboard_windows_file_drop_list_filters_invalid(tmp_path: Path) -> None:
    valid1 = tmp_path / "valid.png"
    valid2 = tmp_path / "valid2.jpg"
    txt = tmp_path / "notes.txt"
    missing = tmp_path / "missing.jpg"
    valid1.write_bytes(b"1")
    valid2.write_bytes(b"2")
    txt.write_text("hi")

    drop_stdout = f"{valid1}\r\n{txt}\r\n{missing}\r\n{valid1}\r\n{valid2}\r\n".encode()
    calls: list[list[str]] = []

    def fake_runner(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        assert kwargs.get("timeout") == 3.5
        if "GetFileDropList" in args[-1]:
            return subprocess.CompletedProcess(args, 0, stdout=drop_stdout, stderr=b"")
        raise AssertionError("GetImage should not run when file drop list has valid images")

    result = read_clipboard_image_paths(
        tmp_path / "dest",
        platform="win32",
        runner=fake_runner,
        which=lambda name: r"C:\Windows\System32\powershell.exe" if name == "powershell" else None,
        timeout=3.5,
    )
    assert result == [valid1.resolve(), valid2.resolve()]
    assert len(calls) == 1


def test_read_clipboard_windows_falls_back_to_image_and_pwsh(tmp_path: Path) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nwin-img"
    txt = tmp_path / "notes.txt"
    txt.write_text("not an image")
    calls: list[list[str]] = []

    def fake_runner(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        if "GetFileDropList" in args[-1]:
            return subprocess.CompletedProcess(args, 0, stdout=f"{txt}\r\n".encode(), stderr=b"")
        return subprocess.CompletedProcess(args, 0, stdout=png_bytes, stderr=b"")

    dest = tmp_path / "dest"
    result = read_clipboard_image_paths(
        dest,
        platform="windows",
        runner=fake_runner,
        which=lambda name: r"C:\Program Files\PowerShell\7\pwsh.exe" if name == "pwsh" else None,
    )
    assert len(result) == 1
    assert result[0].read_bytes() == png_bytes
    assert result[0].parent == dest.resolve()
    assert len(calls) == 2
    assert calls[0][0].endswith("pwsh.exe")


def test_read_clipboard_windows_missing_powershell(tmp_path: Path) -> None:
    result = read_clipboard_image_paths(
        tmp_path / "dest",
        platform="win32",
        runner=lambda *a, **k: pytest.fail("runner should not be called"),
        which=lambda name: None,
    )
    assert result == []


def test_read_clipboard_macos_pngpaste(tmp_path: Path) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nmac-pngpaste"

    def fake_runner(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert args[0] == "/opt/homebrew/bin/pngpaste"
        Path(args[1]).write_bytes(png_bytes)
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    dest = tmp_path / "dest"
    result = read_clipboard_image_paths(
        dest,
        platform="darwin",
        runner=fake_runner,
        which=lambda name: "/opt/homebrew/bin/pngpaste" if name == "pngpaste" else None,
    )
    assert len(result) == 1
    assert result[0].read_bytes() == png_bytes
    assert result[0].suffix == ".png"


def test_read_clipboard_macos_osascript_png_and_tiff_fallback(tmp_path: Path) -> None:
    tiff_bytes = b"II*\x00mac-tiff"
    seen_scripts: list[str] = []

    def fake_runner(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert args[0] == "/usr/bin/osascript"
        script = args[2]
        seen_scripts.append(script)
        if "PNGf" in script:
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"no png")
        assert "TIFF" in script
        # Extract temp file path from `POSIX file "..."`
        start = script.index('POSIX file "') + len('POSIX file "')
        end = script.index('"', start)
        Path(script[start:end]).write_bytes(tiff_bytes)
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    dest = tmp_path / "dest"
    result = read_clipboard_image_paths(
        dest,
        platform="darwin",
        runner=fake_runner,
        which=lambda name: "/usr/bin/osascript" if name == "osascript" else None,
    )
    assert len(seen_scripts) == 2
    assert len(result) == 1
    assert result[0].read_bytes() == tiff_bytes
    assert result[0].suffix == ".tiff"


def test_read_clipboard_linux_wl_paste_and_xclip(tmp_path: Path) -> None:
    wl_bytes = b"\x89PNG\r\n\x1a\nwayland"
    xclip_bytes = b"\x89PNG\r\n\x1a\nx11"
    dest = tmp_path / "dest"

    res_wl = read_clipboard_image_paths(
        dest,
        platform="linux",
        runner=lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=wl_bytes, stderr=b""),
        which=lambda name: f"/usr/bin/{name}" if name in ("wl-paste", "xclip") else None,
    )
    assert len(res_wl) == 1
    assert res_wl[0].read_bytes() == wl_bytes

    def fake_xclip(args: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
        assert args == ["/usr/bin/xclip", "-selection", "clipboard", "-t", "image/png", "-o"]
        return subprocess.CompletedProcess(args, 0, stdout=xclip_bytes, stderr=b"")

    res_x11 = read_clipboard_image_paths(
        dest,
        platform="linux",
        runner=fake_xclip,
        which=lambda name: "/usr/bin/xclip" if name == "xclip" else None,
    )
    assert len(res_x11) == 1
    assert res_x11[0].read_bytes() == xclip_bytes


def test_read_clipboard_handles_errors_timeouts_and_empty(tmp_path: Path) -> None:
    dest = tmp_path / "dest"

    def which_wl(name: str) -> str | None:
        return "/usr/bin/wl-paste" if name == "wl-paste" else None

    def raise_timeout(args: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(args, timeout=1.0)

    def raise_oserror(args: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
        raise OSError("boom")

    def raise_value_error(args: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
        raise ValueError("bad")

    for fn in (raise_timeout, raise_oserror, raise_value_error):
        assert read_clipboard_image_paths(dest, platform="linux", runner=fn, which=which_wl) == []

    # Non-zero exit and whitespace-only stdout
    assert (
        read_clipboard_image_paths(
            dest,
            platform="linux",
            runner=lambda args, **kw: subprocess.CompletedProcess(args, 1, stdout=b"x", stderr=b""),
            which=which_wl,
        )
        == []
    )
    assert (
        read_clipboard_image_paths(
            dest,
            platform="linux",
            runner=lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=b"  \n", stderr=b""),
            which=which_wl,
        )
        == []
    )
    # Missing tools
    assert (
        read_clipboard_image_paths(
            dest,
            platform="linux",
            runner=lambda *a, **kw: pytest.fail("runner should not be called"),
            which=lambda name: None,
        )
        == []
    )

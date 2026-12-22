"""Unit tests for pure-stdlib photo path attachment helpers."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import pytest

from machina.attachments import (
    IMAGE_EXTENSIONS,
    dedupe_attachments,
    format_intent_with_attachments,
    is_probably_image_path,
    normalize_image_path,
    remove_attachment,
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

    # Direct
    assert validate_image_path(str(spaced)) == expected
    # Quoted
    assert validate_image_path(f'"{spaced}"') == expected
    assert validate_image_path(f"'{spaced}'") == expected
    # Relative to base_dir
    assert validate_image_path("my photo (1).png", base_dir=tmp_path) == expected
    # Backslash-escaped spaces and parens
    escaped = str(spaced).replace(" ", r"\ ").replace("(", r"\(").replace(")", r"\)")
    assert validate_image_path(escaped) == expected
    # file:// URI
    uri = f"file://{quote(str(spaced))}"
    assert validate_image_path(uri) == expected
    # Uppercase extension
    upper = tmp_path / "CAPS.JPG"
    upper.write_bytes(b"jpg")
    assert validate_image_path(str(upper)) == upper.resolve()
    # Tilde-prefixed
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

    # Remove by 1-based index
    after_idx = remove_attachment(items, "2")
    assert after_idx == [p1.resolve(), p3.resolve(), spaced.resolve()]

    # Remove by basename (with and without base_dir, including another base_dir)
    after_name = remove_attachment(items, "first.png")
    assert after_name == [p2.resolve(), p3.resolve(), spaced.resolve()]
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    assert remove_attachment(items, "first.png", base_dir=other_dir) == after_name

    # Remove by quoted basename and quoted absolute path
    assert remove_attachment(items, "'first.png'") == after_name
    assert remove_attachment(items, '"first.png"', base_dir=tmp_path) == after_name
    assert remove_attachment(items, f'"{p2}"') == [
        p1.resolve(),
        p3.resolve(),
        spaced.resolve(),
    ]

    # Remove by tilde-prefixed path
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert remove_attachment(items, "~/second.jpg") == [
        p1.resolve(),
        p3.resolve(),
        spaced.resolve(),
    ]

    # Remove by file:// URI and backslash-escaped path
    uri = f"file://{quote(str(spaced))}"
    assert remove_attachment(items, uri) == [p1.resolve(), p2.resolve(), p3.resolve()]
    escaped = str(spaced).replace(" ", r"\ ").replace("(", r"\(").replace(")", r"\)")
    assert remove_attachment(items, escaped) == [p1.resolve(), p2.resolve(), p3.resolve()]

    # Remove by relative path with base_dir and by symlink
    assert remove_attachment(items, "third.webp", base_dir=tmp_path) == [
        p1.resolve(),
        p2.resolve(),
        spaced.resolve(),
    ]
    if symlink.exists():
        assert remove_attachment(items, str(symlink)) == [p2.resolve(), p3.resolve(), spaced.resolve()]

    # Remove by resolved path
    after_path = remove_attachment(items, str(p3.resolve()))
    assert after_path == [p1.resolve(), p2.resolve(), spaced.resolve()]

    # Clear all
    assert remove_attachment(items, None) == []
    assert remove_attachment(items, "") == []
    assert remove_attachment(items, "   ") == []
    assert remove_attachment(items, "all") == []
    assert remove_attachment(items, "CLEAR") == []

    # Invalid selectors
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

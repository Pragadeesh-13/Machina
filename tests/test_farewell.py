"""Unit tests for machina.farewell."""

import machina
from machina import farewell


def test_farewell_returns_expected_string() -> None:
    result = farewell()
    assert isinstance(result, str)
    assert result == "farewell machina"


def test_farewell_is_exported_and_deterministic() -> None:
    assert machina.farewell is farewell
    assert machina.farewell() == "farewell machina"
    assert [farewell() for _ in range(3)] == ["farewell machina"] * 3


def test_version_and_docstring_preserved() -> None:
    assert machina.__version__ == "0.1.0"
    assert machina.__doc__ == (
        "Machina — Local-first, deterministic Software Factory Control Plane."
    )

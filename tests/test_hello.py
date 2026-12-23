"""Unit tests for the machina.hello_world() helper."""

from __future__ import annotations

import machina
from machina import hello_world


def test_hello_world_returns_canonical_greeting() -> None:
    result = hello_world()
    assert isinstance(result, str)
    assert result == "Hello, Machina!"
    assert machina.hello_world() == "Hello, Machina!"


def test_hello_world_preserves_version_and_is_deterministic() -> None:
    assert machina.__version__ == "0.1.0"
    assert hello_world() == hello_world() == "Hello, Machina!"

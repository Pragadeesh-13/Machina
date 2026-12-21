"""Tests for the Machina CLI."""

from pathlib import Path

from typer.testing import CliRunner

from machina.cli import app

runner = CliRunner()


def test_cli_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert "machina 0.1.0" in result.stdout


def test_cli_init(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    result = runner.invoke(app, ["init", str(tmp_path)])
    assert result.exit_code == 0
    assert (tmp_path / ".machina" / "config.yaml").exists()

    # Running again without --force should fail cleanly
    again = runner.invoke(app, ["init", str(tmp_path)])
    assert again.exit_code == 1

    # Running with --force succeeds
    forced = runner.invoke(app, ["init", str(tmp_path), "--force"])
    assert forced.exit_code == 0

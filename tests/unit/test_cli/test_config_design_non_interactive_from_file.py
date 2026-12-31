"""A non-interactive design adds its fixed test after --from-file's tests."""

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli


def design_non_interactive_from(tmp_path, text):
    base = tmp_path / "base.yaml"
    base.write_text(text)
    out = tmp_path / "out.yaml"
    result = CliRunner().invoke(
        cli,
        [
            "config",
            "design",
            "--output",
            str(out),
            "--from-file",
            str(base),
            "--non-interactive",
        ],
    )
    return result, out


def test_design_adds_its_fixed_test_after_the_from_file_tests(tmp_path):
    result, out = design_non_interactive_from(tmp_path, "tests:\n  - name: FromBase\n")

    assert result.exit_code == 0, result.output
    names = [test["name"] for test in yaml.safe_load(out.read_text())["tests"]]
    assert names == ["FromBase", "Auto-generated Test"]


@pytest.mark.parametrize(
    "text",
    ["tests:\n  a: 1\n", "tests: [\n"],
    ids=["tests-not-a-list", "invalid-yaml"],
)
def test_design_refuses_a_from_file_the_interactive_designer_refuses(tmp_path, text):
    # The same reader serves both modes: a file it cannot add a test to, or
    # cannot parse, ends the command before anything is written
    result, out = design_non_interactive_from(tmp_path, text)

    assert result.exit_code == 1
    assert "Error loading base configuration" in result.output
    assert not out.exists()

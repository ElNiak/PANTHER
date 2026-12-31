"""``panther config design`` replaces a file without a question under --overwrite.

With ``--non-interactive`` it never asks: a file that is there ends the command
unless ``--overwrite`` is named, whatever the standard input holds.
"""

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli

QUESTION = "already exists. Overwrite?"
OLD = "tests:\n  - name: Old\n"


@pytest.fixture
def out(tmp_path):
    """Return the output path, where a configuration with one test is."""
    path = tmp_path / "out.yaml"
    path.write_text(OLD)
    return path


def _design(out, *options, typed=""):
    return CliRunner().invoke(
        cli, ["config", "design", "--output", str(out), *options], input=typed
    )


def _names(path):
    return [test["name"] for test in yaml.safe_load(path.read_text())["tests"]]


@pytest.mark.parametrize("typed", ["", "y\n", "n\n"], ids=["nothing", "yes", "no"])
@pytest.mark.parametrize("extra", [(), ("--quick",)], ids=["alone", "with-quick"])
def test_non_interactive_keeps_an_existing_file_and_names_the_switch(out, typed, extra):
    """No answer on the standard input takes the place of the switch."""
    result = _design(out, "--non-interactive", *extra, typed=typed)

    assert result.exit_code == 1
    assert QUESTION not in result.output
    (told,) = (line for line in result.output.splitlines() if str(out) in line)
    assert "already exists" in told
    assert "--overwrite" in told
    assert out.read_text() == OLD


def test_the_refusal_of_a_name_with_a_line_break_is_one_line(tmp_path):
    """The name is shown so that no control character reaches the terminal."""
    out = tmp_path / "a\nb.yaml"
    out.write_text(OLD)

    result = _design(out, "--non-interactive")

    assert result.exit_code == 1
    (told,) = (line for line in result.output.splitlines() if "b.yaml" in line)
    assert "a\\nb.yaml" in told
    assert "--overwrite" in told
    assert out.read_text() == OLD


def test_non_interactive_replaces_the_file_under_the_switch(out):
    """The switch is all it needs."""
    result = _design(out, "--non-interactive", "--overwrite")

    assert result.exit_code == 0, result.output
    assert QUESTION not in result.output
    assert _names(out) == ["Auto-generated Test"]


@pytest.mark.parametrize("options", [(), ("--overwrite",)], ids=["without", "with"])
def test_non_interactive_writes_a_new_file_with_and_without_the_switch(
    tmp_path, options
):
    """The switch is not needed where nothing is replaced."""
    result = _design(tmp_path / "new.yaml", "--non-interactive", *options)

    assert result.exit_code == 0, result.output
    assert _names(tmp_path / "new.yaml") == ["Auto-generated Test"]


def test_the_designer_skips_the_question_under_the_switch(out):
    """The first answer goes to the test's name, not to the question."""
    result = _design(out, "--quick", "--overwrite", typed="T\nD\n\n")

    assert result.exit_code == 0, result.output
    assert QUESTION not in result.output
    assert _names(out) == ["T"]


@pytest.mark.parametrize("answer", ["y", "n"])
def test_the_designer_asks_without_the_switch(out, answer):
    """The question and both of its answers stay."""
    result = _design(out, "--quick", typed=f"{answer}\nT\nD\n\n")

    assert result.exit_code == 0, result.output
    assert QUESTION in result.output
    assert _names(out) == (["T"] if answer == "y" else ["Old"])


@pytest.mark.parametrize(
    ("options", "added"),
    [(("--non-interactive",), "Auto-generated Test"), (("--quick",), "T")],
    ids=["non-interactive", "quick"],
)
def test_a_test_is_added_to_a_file_in_place(out, options, added):
    """The file is read before it is replaced, so its own test is kept."""
    result = _design(
        out, "--from-file", str(out), "--overwrite", *options, typed="T\nD\n\n"
    )

    assert result.exit_code == 0, result.output
    assert _names(out) == ["Old", added]

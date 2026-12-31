"""An interactive command that ends early says so once and exits 1.

Input that ends at a prompt, and a Ctrl-C there, print ``Aborted!`` and no
error with an empty reason. An error of the command's own is told once.
"""

from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from panther.cli.commands import tutorial as tutorial_module
from panther.cli.core.main import cli

RUN_TUTORIAL = "panther.tools.plugins.plugin_creator.run_tutorial"
READ_LINE = "click.termui.visible_prompt_func"
PROMPTING = {
    "design": ("config", "design", "-o", "out.yaml"),
    "design-quick": ("config", "design", "-o", "out.yaml", "--quick"),
    "tutorial-configuration": ("tutorial", "run", "configuration"),
    "template-experiment": ("create", "template", "experiment", "--interactive"),
    "template-service": ("create", "template", "service", "--interactive"),
    "template-environment": ("create", "template", "environment", "--interactive"),
    "tutorial-interactive": ("tutorial", "interactive"),
}


@pytest.fixture(autouse=True)
def in_tmp_path(tmp_path, monkeypatch):
    """Make the test's own folder the current one."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(*arguments, typed=""):
    return CliRunner().invoke(cli, arguments, input=typed)


@pytest.mark.parametrize("command", PROMPTING)
def test_input_that_ends_at_the_first_prompt_is_an_abort(command, in_tmp_path):
    """No error is told, and nothing is written."""
    result = _run(*PROMPTING[command])

    assert result.exit_code == 1
    assert result.output.count("Aborted!") == 1
    assert "❌" not in result.output
    assert list(in_tmp_path.iterdir()) == []


@pytest.mark.parametrize("command", PROMPTING)
def test_ctrl_c_at_the_first_prompt_is_an_abort(command, in_tmp_path):
    """Click turns it into the same abort."""

    @click.command()
    def interrupted():
        # The runner puts its own reader in place, so this one goes on top
        with patch(READ_LINE, side_effect=KeyboardInterrupt):
            cli.main(list(PROMPTING[command]), standalone_mode=False)

    result = CliRunner().invoke(interrupted)

    assert result.exit_code == 1
    assert result.output.count("Aborted!") == 1
    assert "❌" not in result.output
    assert list(in_tmp_path.iterdir()) == []


def test_a_from_file_that_cannot_be_read_is_told_once(in_tmp_path):
    """The reason is told, without a second line that has none."""
    (in_tmp_path / "base.yaml").write_text("tests: [\n")

    result = _run(*PROMPTING["design"], "--from-file", "base.yaml")

    assert result.exit_code == 1
    assert result.output.count("❌") == 1
    assert "Error loading base configuration" in result.output
    assert "Design session failed" not in result.output


def test_a_template_that_cannot_be_written_is_told_with_one_mark(in_tmp_path):
    """The message has the mark of every error, once."""
    (in_tmp_path / "folder").mkdir()

    result = _run("create", "template", "experiment", "--output", "folder")

    assert result.exit_code == 1
    assert result.output.count("❌") == 1
    assert "❌ Error creating template: " in result.output


def test_each_run_in_one_process_shows_its_own_error(in_tmp_path):
    """The error of a later run is in that run's output, not in the first one's."""
    for folder in ("one", "two"):
        (in_tmp_path / folder).mkdir()
        result = _run("create", "template", "experiment", "--output", folder)

        assert result.output.count("❌") == 1
        assert f"'{folder}'" in result.output


@pytest.mark.parametrize("tutorial_type", ["service", "environment", "protocol"])
def test_a_tutorial_that_ends_with_an_error_is_told_once(tutorial_type):
    """Its exit is no further error."""
    with patch(RUN_TUTORIAL, return_value=3):
        result = _run("tutorial", "run", tutorial_type)

    assert result.exit_code == 1
    assert result.output.count("❌") == 1
    assert f"Tutorial '{tutorial_type}' encountered issues" in result.output


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (RuntimeError("no luck"), "Error running tutorial: no luck"),
        (ImportError("no luck"), "Tutorial system not available: no luck"),
    ],
    ids=["error", "import-error"],
)
def test_a_tutorial_that_cannot_run_is_told_once(error, message):
    """Neither of the command's own handlers adds a second error."""
    with patch(RUN_TUTORIAL, side_effect=error):
        result = _run("tutorial", "run", "service")

    assert result.exit_code == 1
    assert result.output.count("❌") == 1
    assert message in result.output


def test_the_tutorial_menu_shows_on_a_terminal_with_colors(monkeypatch):
    """Each line of the menu uses a style that the colors know."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")

    result = CliRunner().invoke(
        cli, ("tutorial", "interactive"), input="q\n", color=True
    )

    assert result.exit_code == 0, result.output
    assert "\x1b[" in result.output


def test_an_error_in_the_tutorial_menu_exits_1(monkeypatch):
    """A caller can tell it from a session that the user ended."""

    def broken(*_args, **_kwargs):
        raise RuntimeError("no luck")

    monkeypatch.setattr(tutorial_module.click, "prompt", broken)
    result = _run("tutorial", "interactive")

    assert result.exit_code == 1
    assert result.output.count("❌") == 1
    assert "Error in interactive mode: no luck" in result.output


@pytest.mark.parametrize(
    ("ends", "code"),
    [(3, 1), (KeyboardInterrupt, 130)],
    ids=["failed", "interrupted"],
)
def test_the_tutorial_menu_exits_with_the_code_of_a_failed_tutorial(ends, code):
    """The user who then wants no other tutorial leaves with that failure."""
    with patch(RUN_TUTORIAL, side_effect=[ends]):
        result = _run("tutorial", "interactive", typed="1\nn\n")

    assert result.exit_code == code


def test_the_tutorial_menu_exits_0_when_the_last_tutorial_went_well():
    """An earlier failure does not count once another tutorial was chosen."""
    with patch(RUN_TUTORIAL, side_effect=[3, 0]):
        result = _run("tutorial", "interactive", typed="1\ny\n1\nn\n")

    assert result.exit_code == 0, result.output


def test_the_tutorial_menu_goes_on_after_a_tutorial_that_failed():
    """The failed tutorial's exit does not end the menu."""
    with patch(RUN_TUTORIAL, return_value=3):
        result = _run("tutorial", "interactive", typed="1\ny\nq\n")

    assert result.exit_code == 0, result.output
    assert result.output.count("Available Tutorials:") == 2

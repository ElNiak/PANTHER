"""The configuration tutorial is the designer, and ignored options say so.

``panther tutorial run configuration`` asks what ``panther config design`` asks
and saves its file in the folder of ``--output-dir``, or else in the current
one. ``--mode``, ``--level`` and ``--interactive/--no-interactive`` change no
tutorial, and each prints one line when it is named.
"""

import json
import os
import re
from unittest.mock import patch

import click
import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands import tutorial as tutorial_module
from panther.cli.core.main import cli

FILE_NAME = "my-experiment.yaml"
ANSWERS = (
    "My test",
    "What it is for",
    "docker_compose",
    "2",
    "40",
    "quic",
    "rfc9000",
    "picoquic",
    "aioquic",
    "y",
)
RUN_TUTORIAL = "panther.tools.plugins.plugin_creator.run_tutorial"
OPTIONS = [
    (("--mode", "guided"), "--mode"),
    (("--mode", "quick"), "--mode"),
    (("--level", "beginner"), "--level"),
    (("--level", "advanced"), "--level"),
    (("--interactive",), "--interactive"),
    (("--no-interactive",), "--no-interactive"),
]
OPTION_IDS = [" ".join(typed) for typed, _named in OPTIONS]


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def in_tmp_path(tmp_path, monkeypatch):
    """Make the test's own folder the current one."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def warnings(monkeypatch):
    """Collect the command's warnings, which go through the logger."""
    said = []
    monkeypatch.setattr(tutorial_module, "warning_message", said.append)
    return said


def _typed(*answers):
    return "".join(f"{answer}\n" for answer in answers)


def _run_configuration(runner, *options, answers=ANSWERS):
    return runner.invoke(
        cli, ["tutorial", "run", "configuration", *options], input=_typed(*answers)
    )


def _files(folder):
    return sorted(
        str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file()
    )


def _check_the_answers_reached(file):
    """Fail unless the file holds the answers that no default gives."""
    (test,) = yaml.safe_load(file.read_text())["tests"]
    assert test["name"] == "My test"
    assert test["iterations"] == 2
    assert test["services"]["client"]["implementation"]["name"] == "aioquic"


class TestTheConfigurationTutorial:
    """Tests for `panther tutorial run configuration`."""

    @pytest.mark.parametrize("exists", [False, True], ids=["new", "existing"])
    def test_the_designers_file_goes_into_the_named_folder(
        self, runner, in_tmp_path, exists
    ):
        """The answers reach the file, which is the only one written."""
        folder = in_tmp_path / "my work" / "out"
        if exists:
            folder.mkdir(parents=True)

        result = _run_configuration(runner, "--output-dir", "my work/out")

        assert result.exit_code == 0, result.output
        assert _files(in_tmp_path) == [f"my work/out/{FILE_NAME}"]
        _check_the_answers_reached(folder / FILE_NAME)
        assert str(folder / FILE_NAME) in result.output

    def test_without_the_option_the_file_goes_into_the_current_folder(
        self, runner, in_tmp_path
    ):
        """The current folder receives it, and its path is told before any question."""
        result = _run_configuration(runner)

        assert result.exit_code == 0, result.output
        assert _files(in_tmp_path) == [FILE_NAME]
        path_at = result.output.index(str(in_tmp_path / FILE_NAME))
        assert path_at < result.output.index("Test name")

    def test_it_writes_what_config_design_writes(self, runner, in_tmp_path):
        """The same answers give the same file."""
        _run_configuration(runner)
        result = runner.invoke(
            cli, ["config", "design", "-o", "designed.yaml"], input=_typed(*ANSWERS)
        )

        assert result.exit_code == 0, result.output
        written = (in_tmp_path / FILE_NAME).read_text()
        assert written == (in_tmp_path / "designed.yaml").read_text()

    @pytest.mark.parametrize("overwrite", [False, True], ids=["kept", "replaced"])
    def test_a_file_already_there_is_replaced_only_when_the_user_says_so(
        self, runner, in_tmp_path, overwrite
    ):
        """The designer asks before it touches the file."""
        (in_tmp_path / FILE_NAME).write_text("mine\n")
        answers = ("y", *ANSWERS) if overwrite else ("n",)

        result = _run_configuration(runner, answers=answers)

        assert result.exit_code == 0, result.output
        assert "already exists. Overwrite?" in result.output
        kept = (in_tmp_path / FILE_NAME).read_text() == "mine\n"
        assert kept is not overwrite

    def test_a_design_that_is_not_saved_is_not_called_completed(
        self, runner, in_tmp_path, monkeypatch
    ):
        """Only the designer speaks of the outcome, as only it knows it."""
        successes = []
        monkeypatch.setattr(tutorial_module, "success_message", successes.append)

        result = _run_configuration(runner, answers=(*ANSWERS[:-1], "n"))

        assert result.exit_code == 0, result.output
        assert _files(in_tmp_path) == []
        assert successes == []

    def test_answers_that_end_early_write_nothing_and_exit_1(self, runner, in_tmp_path):
        """The input ends at the third question."""
        result = _run_configuration(runner, answers=ANSWERS[:2])

        assert result.exit_code == 1
        assert _files(in_tmp_path) == []

    def test_a_file_as_the_folder_is_refused_before_the_first_question(
        self, runner, in_tmp_path
    ):
        """It is a usage error, and the file stays as it is."""
        (in_tmp_path / "out").write_text("mine\n")

        result = _run_configuration(runner, "--output-dir", "out")

        assert result.exit_code == 2
        assert "Invalid value for '--output-dir': Directory" in result.output
        assert "Test name" not in result.output
        assert (in_tmp_path / "out").read_text() == "mine\n"

    def test_a_read_only_folder_is_refused_before_the_first_question(
        self, runner, in_tmp_path
    ):
        """No answer is asked for that could not be saved."""
        closed = in_tmp_path / "closed"
        closed.mkdir(mode=0o500)
        if os.access(closed, os.W_OK):
            pytest.skip("this user writes into a read-only folder")

        result = _run_configuration(runner, "--output-dir", "closed")

        assert result.exit_code == 2
        assert "is not writable" in result.output
        assert "Test name" not in result.output

    def test_the_interactive_menu_starts_it_too(self, runner, in_tmp_path, warnings):
        """The fourth entry asks the designer's questions, and names no option."""
        result = runner.invoke(
            cli, ["tutorial", "interactive"], input=_typed("4", *ANSWERS, "n")
        )

        assert result.exit_code == 0, result.output
        assert _files(in_tmp_path) == [FILE_NAME]
        assert warnings == []

    def test_the_list_describes_the_designer(self, runner):
        """It promises questions and a file, and says that nothing is checked."""
        result = runner.invoke(
            cli,
            ["tutorial", "list", "--category", "configuration", "--format", "json"],
        )

        (entry,) = json.loads(result.output)
        assert "panther config design" in entry["description"]
        assert "explains little" in entry["description"]
        assert "does not check the file" in entry["description"]
        promised = json.dumps(entry)
        for word in ("Template", "substitution", "Validation", "Parametric"):
            assert word not in promised


class TestTheOptionsThatChangeNoTutorial:
    """Tests for `--mode`, `--level` and `--interactive/--no-interactive`."""

    @pytest.mark.parametrize("tutorial_type", ["service", "environment", "protocol"])
    @pytest.mark.parametrize(("typed", "named"), OPTIONS, ids=OPTION_IDS)
    def test_naming_one_prints_one_line(
        self, runner, warnings, tutorial_type, typed, named
    ):
        """Its default value, typed out, counts as named."""
        with patch(RUN_TUTORIAL, return_value=0) as mock_fn:
            result = runner.invoke(cli, ["tutorial", "run", tutorial_type, *typed])

        assert result.exit_code == 0, result.output
        assert warnings == [f"{named} does not change the tutorial"]
        mock_fn.assert_called_once_with(tutorial_type, None)

    def test_the_configuration_tutorial_prints_the_lines_and_asks_all_the_same(
        self, runner, in_tmp_path, warnings
    ):
        """All three named give three lines, and the designer still asks."""
        result = _run_configuration(
            runner, "--no-interactive", "--level", "advanced", "--mode", "quick"
        )

        assert result.exit_code == 0, result.output
        assert warnings == [
            "--mode does not change the tutorial",
            "--level does not change the tutorial",
            "--no-interactive does not change the tutorial",
        ]
        assert _files(in_tmp_path) == [FILE_NAME]
        _check_the_answers_reached(in_tmp_path / FILE_NAME)

    @pytest.mark.parametrize("tutorial_type", ["service", "environment", "protocol"])
    def test_none_named_prints_no_line(self, runner, warnings, tutorial_type):
        """The defaults are not options the user named."""
        with patch(RUN_TUTORIAL, return_value=0):
            result = runner.invoke(cli, ["tutorial", "run", tutorial_type])

        assert result.exit_code == 0, result.output
        assert warnings == []

    def test_the_line_is_shown_without_verbose(self, runner):
        """The command's default log level lets the line through."""
        with patch(RUN_TUTORIAL, return_value=0):
            result = runner.invoke(
                cli, ["tutorial", "run", "service", "--level", "advanced"]
            )

        assert "--level does not change the tutorial" in result.output

    def test_the_help_says_the_same(self):
        """Each option's own help says it, and no example names one."""
        run = tutorial_module.run
        for name in ("mode", "level", "interactive"):
            (option,) = (param for param in run.params if param.name == name)
            assert option.help.startswith("Does not change the tutorial")
            assert ("closing tips" in option.help) == (name == "mode")
        text = run.get_help(click.Context(run, info_name="run"))
        examples = text.split("Examples:")[1].split("Options:")[0]
        assert not re.search(r"--(mode|level|(no-)?interactive)\b", examples)

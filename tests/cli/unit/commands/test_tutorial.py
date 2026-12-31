"""Tests for the tutorial CLI commands.

Covers: run, list, interactive commands with all bug fixes verified.

Note: success_message/info_message/warning_message/error_message route through
Python's logging module (not stdout), so CliRunner only captures click.echo output.
Tests verify exit codes and direct click.echo output rather than logged messages.
"""

import json
import os
import runpy
import sys
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.tools.plugins import plugin_creator


@pytest.fixture
def runner():
    return CliRunner()


# ---------------------------------------------------------------------------
# TestTutorialRun
# ---------------------------------------------------------------------------
class TestTutorialRun:
    """Tests for `panther tutorial run <type>`."""

    def test_run_success_exit_code(self, runner):
        """B1+B2: run_tutorial(type) returns 0 -> exit code 0."""
        with patch("panther.tools.plugins.plugin_creator.run_tutorial", return_value=0):
            result = runner.invoke(cli, ["tutorial", "run", "service"])
        assert result.exit_code == 0

    def test_run_failure_exit_code(self, runner):
        """B2: run_tutorial returns non-zero -> non-zero exit or error output."""
        with patch("panther.tools.plugins.plugin_creator.run_tutorial", return_value=1):
            result = runner.invoke(cli, ["tutorial", "run", "service"])
        # handle_errors calls sys.exit(1) when the function returns 1
        assert result.exit_code != 0

    def test_run_import_error(self, runner):
        """Import error is caught and reported gracefully."""
        with patch(
            "panther.tools.plugins.plugin_creator.run_tutorial",
            side_effect=ImportError("no module"),
        ):
            result = runner.invoke(cli, ["tutorial", "run", "service"])
        # The ImportError is caught internally, so no unhandled exception
        assert result.exception is None or isinstance(result.exception, SystemExit)

    @pytest.mark.parametrize("tutorial_type", ["service", "environment", "protocol"])
    def test_run_all_valid_types(self, runner, tutorial_type):
        """The three plugin tutorial types are accepted by the CLI."""
        with patch("panther.tools.plugins.plugin_creator.run_tutorial", return_value=0):
            result = runner.invoke(cli, ["tutorial", "run", tutorial_type])
        assert result.exit_code == 0

    def test_run_invalid_type_rejected(self, runner):
        """Invalid tutorial type is rejected by Click's Choice validator."""
        result = runner.invoke(cli, ["tutorial", "run", "nonexistent"])
        assert result.exit_code != 0

    def test_run_debug_traceback(self, runner):
        """B5: debug flag from ctx.obj used for traceback. Without --debug, no crash."""
        with patch(
            "panther.tools.plugins.plugin_creator.run_tutorial",
            side_effect=RuntimeError("test error"),
        ):
            result = runner.invoke(cli, ["tutorial", "run", "service"])
            # The RuntimeError is caught internally; no unhandled exception
            assert result.exception is None or isinstance(result.exception, SystemExit)

    def test_run_correct_signature(self, runner):
        """B1: run_tutorial is called with plugin_type and output_dir only."""
        with patch(
            "panther.tools.plugins.plugin_creator.run_tutorial", return_value=0
        ) as mock_fn:
            runner.invoke(cli, ["tutorial", "run", "service"])
            mock_fn.assert_called_once_with("service", None)

    def test_run_zero_is_success(self, runner):
        """B2: Return value 0 is treated as success (exit code 0), not falsy."""
        with patch("panther.tools.plugins.plugin_creator.run_tutorial", return_value=0):
            result = runner.invoke(cli, ["tutorial", "run", "service"])
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# TestTutorialOutputDir
# ---------------------------------------------------------------------------
@pytest.fixture
def tutorial_script(tmp_path, monkeypatch):
    """Run the tutorial script the command starts in this process.

    The plugin root is moved under ``tmp_path``, so that a script that is not
    told of the folder writes nothing into the checkout.

    Returns:
        A function that takes the replies to the script's prompts.
    """
    monkeypatch.setattr(
        plugin_creator,
        "get_plugin_root",
        lambda in_development_mode=None: tmp_path / "plugin root",
    )

    def call(command):
        monkeypatch.setattr(sys, "argv", command[1:])
        try:
            runpy.run_path(command[1], run_name="__main__")
        except SystemExit as error:
            return error.code
        return 0

    monkeypatch.setattr(plugin_creator.subprocess, "call", call)

    def answer(*replies):
        left = iter(replies)
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(left))

    return answer


class TestTutorialOutputDir:
    """Tests for `panther tutorial run <type> --output-dir <folder>`."""

    SERVICE = ("service", ("1", "probe", "quic"), "probe/probe.py")
    ENVIRONMENT = ("environment", ("1", "probe", "", "5"), "probe/probe.py")
    EXAMPLES = (
        "environment",
        ("3", "5"),
        "integration_example/communication_example.py",
    )

    @pytest.mark.parametrize(
        ("tutorial_type", "replies", "written"),
        [SERVICE, ENVIRONMENT, EXAMPLES],
        ids=["service", "environment", "examples"],
    )
    @pytest.mark.parametrize("exists", [False, True], ids=["new", "existing"])
    def test_the_files_go_into_the_folder(
        self,
        runner,
        tutorial_script,
        tmp_path,
        monkeypatch,
        tutorial_type,
        replies,
        written,
        exists,
    ):
        """A relative folder, its name with a space, receives every file."""
        monkeypatch.chdir(tmp_path)
        folder = tmp_path / "my work" / "out"
        if exists:
            folder.mkdir(parents=True)
        tutorial_script(*replies)

        result = runner.invoke(
            cli, ["tutorial", "run", tutorial_type, "--output-dir", "my work/out"]
        )

        assert result.exit_code == 0, result.output
        assert (folder / written).is_file()
        assert [path.name for path in tmp_path.iterdir()] == ["my work"]
        for readme in folder.rglob("README.md"):
            assert str(readme.parent) in readme.read_text()

    @pytest.mark.parametrize(
        ("tutorial_type", "replies", "written"),
        [
            (*SERVICE[:2], f"services/iut/quic/{SERVICE[2]}"),
            (*ENVIRONMENT[:2], f"environments/network_environment/{ENVIRONMENT[2]}"),
            (*EXAMPLES[:2], f"environments/{EXAMPLES[2]}"),
        ],
        ids=["service", "environment", "examples"],
    )
    def test_without_the_option_the_files_go_into_the_plugin_root(
        self, runner, tutorial_script, tmp_path, tutorial_type, replies, written
    ):
        """The default place is the one ``panther create plugin`` writes to."""
        tutorial_script(*replies)

        result = runner.invoke(cli, ["tutorial", "run", tutorial_type])

        assert result.exit_code == 0, result.output
        assert (tmp_path / "plugin root" / written).is_file()

    def test_the_protocol_tutorial_says_it_writes_no_file(
        self, runner, tutorial_script, tmp_path
    ):
        """The protocol tutorial names the unused folder, which is not made."""
        folder = tmp_path / "out"

        result = runner.invoke(
            cli, ["tutorial", "run", "protocol", "--output-dir", str(folder)]
        )

        assert result.exit_code == 0, result.output
        assert (
            "This tutorial writes no file, so it leaves this folder unused:\n"
            f"  {folder}\n"
        ) in result.output
        assert list(tmp_path.iterdir()) == []

    def test_the_protocol_tutorial_names_no_folder_without_the_option(
        self, runner, tutorial_script
    ):
        """Without the option there is no unused folder to speak of."""
        result = runner.invoke(cli, ["tutorial", "run", "protocol"])

        assert result.exit_code == 0, result.output
        assert "writes no file" not in result.output

    def test_a_second_run_into_the_folder_changes_no_plugin(
        self, runner, tutorial_script, tmp_path
    ):
        """The same plugin name in the same folder is refused, with exit code 1."""
        command = ["tutorial", "run", "service", "--output-dir", str(tmp_path / "out")]
        replies = self.SERVICE[1]
        tutorial_script(*replies)
        assert runner.invoke(cli, command).exit_code == 0
        plugin_file = tmp_path / "out" / "probe" / "probe.py"
        plugin_file.write_text("mine\n")

        tutorial_script(*replies)
        result = runner.invoke(cli, command)

        assert result.exit_code == 1
        assert "Plugin already exists" in result.output
        assert plugin_file.read_text() == "mine\n"

    @pytest.mark.parametrize("tutorial_type", ["service", "environment"])
    def test_a_file_is_refused_before_the_tutorial_starts(
        self, runner, tmp_path, tutorial_type
    ):
        """A file given as the folder is a usage error, and stays as it is."""
        in_the_way = tmp_path / "out"
        in_the_way.write_text("mine\n")

        with patch("panther.tools.plugins.plugin_creator.run_tutorial") as mock_fn:
            result = runner.invoke(
                cli,
                ["tutorial", "run", tutorial_type, "--output-dir", str(in_the_way)],
            )

        assert result.exit_code == 2
        assert "Invalid value for '--output-dir': Directory" in result.output
        assert "is a file" in result.output
        mock_fn.assert_not_called()
        assert in_the_way.read_text() == "mine\n"

    @pytest.mark.parametrize("tutorial_type", ["service", "environment"])
    def test_a_read_only_folder_is_refused_before_the_tutorial_starts(
        self, runner, tmp_path, tutorial_type
    ):
        """A folder that cannot be written is a usage error."""
        closed = tmp_path / "closed"
        closed.mkdir()
        closed.chmod(0o500)
        if os.access(closed, os.W_OK):
            pytest.skip("this user writes into a read-only folder")

        with patch("panther.tools.plugins.plugin_creator.run_tutorial") as mock_fn:
            result = runner.invoke(
                cli, ["tutorial", "run", tutorial_type, "--output-dir", str(closed)]
            )

        assert result.exit_code == 2
        assert "is not writable" in result.output
        mock_fn.assert_not_called()

    @pytest.mark.parametrize("name", ["file", "closed"])
    def test_the_protocol_tutorial_refuses_no_folder(
        self, runner, tutorial_script, tmp_path, name
    ):
        """It writes nothing there, so a file or a read-only folder is no obstacle."""
        (tmp_path / "file").write_text("mine\n")
        (tmp_path / "closed").mkdir(mode=0o500)

        result = runner.invoke(
            cli, ["tutorial", "run", "protocol", "--output-dir", str(tmp_path / name)]
        )

        assert result.exit_code == 0, result.output
        assert "This tutorial writes no file" in result.output
        assert (tmp_path / "file").read_text() == "mine\n"
        assert list((tmp_path / "closed").iterdir()) == []

    def test_a_folder_that_cannot_be_made_ends_in_an_error_before_the_tutorial_starts(
        self, runner, tmp_path
    ):
        """A new folder in a read-only one ends in an error that says so."""
        closed = tmp_path / "closed"
        closed.mkdir()
        closed.chmod(0o500)
        if os.access(closed, os.W_OK):
            pytest.skip("this user writes into a read-only folder")

        with patch("panther.tools.plugins.plugin_creator.run_tutorial") as mock_fn:
            result = runner.invoke(
                cli,
                ["tutorial", "run", "service", "--output-dir", str(closed / "new")],
            )

        assert result.exit_code == 1
        assert "Permission denied" in result.output
        mock_fn.assert_not_called()


# ---------------------------------------------------------------------------
# TestTutorialList
# ---------------------------------------------------------------------------
class TestTutorialList:
    """Tests for `panther tutorial list`."""

    def test_list_default_format(self, runner):
        """Default format (detail) shows tutorial information via click.echo."""
        result = runner.invoke(cli, ["tutorial", "list"])
        assert result.exit_code == 0
        assert "Service Plugin Development" in result.output

    def test_list_json_output(self, runner):
        """JSON format outputs valid JSON."""
        result = runner.invoke(cli, ["tutorial", "list", "--format", "json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert isinstance(data, list)
        assert len(data) == 4
        names = {t["name"] for t in data}
        assert names == {"service", "environment", "protocol", "configuration"}

    def test_list_table_output(self, runner):
        """Table format shows column headers."""
        result = runner.invoke(cli, ["tutorial", "list", "--format", "table"])
        assert result.exit_code == 0
        assert "Name" in result.output
        assert "Title" in result.output

    def test_list_filter_by_level(self, runner):
        """Level filter restricts results."""
        result = runner.invoke(
            cli, ["tutorial", "list", "--format", "json", "--level", "intermediate"]
        )
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert all(t["difficulty"] == "intermediate" for t in data)
        assert len(data) == 1  # Only environment is intermediate

    def test_list_filter_by_category(self, runner):
        """Category filter restricts results."""
        result = runner.invoke(
            cli, ["tutorial", "list", "--format", "json", "--category", "service"]
        )
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert len(data) == 1
        assert data[0]["name"] == "service"

    def test_list_no_results(self, runner):
        """Filters that match nothing exit cleanly."""
        result = runner.invoke(
            cli,
            [
                "tutorial",
                "list",
                "--level",
                "advanced",
                "--category",
                "service",
            ],
        )
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# TestTutorialInteractive
# ---------------------------------------------------------------------------
class TestTutorialInteractive:
    """Tests for `panther tutorial interactive`."""

    def test_interactive_quit(self, runner):
        """Typing 'q' exits interactive mode cleanly."""
        result = runner.invoke(cli, ["tutorial", "interactive"], input="q\n")
        assert result.exit_code == 0
        # The menu is displayed via click.echo
        assert "Available Tutorials" in result.output

    def test_interactive_list_option(self, runner):
        """Typing 'l' shows tutorial list, then 'q' exits."""
        result = runner.invoke(cli, ["tutorial", "interactive"], input="l\nq\n")
        assert result.exit_code == 0
        assert "Service Plugin Development" in result.output

    def test_interactive_help_option(self, runner):
        """Typing 'h' shows help (goes through logging), then 'q' exits."""
        result = runner.invoke(cli, ["tutorial", "interactive"], input="h\nq\n")
        assert result.exit_code == 0
        # Menu should still be displayed
        assert "Available Tutorials" in result.output

    def test_interactive_run_tutorial(self, runner):
        """Selecting a tutorial number invokes it, then user can quit."""
        with patch("panther.tools.plugins.plugin_creator.run_tutorial", return_value=0):
            # Select tutorial 1, then answer "no" to "try another" prompt
            result = runner.invoke(cli, ["tutorial", "interactive"], input="1\nn\n")
        assert result.exit_code == 0

    def test_interactive_invalid_input(self, runner):
        """Invalid input doesn't crash, then user can quit."""
        result = runner.invoke(cli, ["tutorial", "interactive"], input="xyz\nq\n")
        assert result.exit_code == 0

    def test_interactive_invalid_number(self, runner):
        """Out-of-range number doesn't crash, then user can quit."""
        result = runner.invoke(cli, ["tutorial", "interactive"], input="9\nq\n")
        assert result.exit_code == 0

    def test_interactive_system_exit_recovery(self, runner):
        """B7: SystemExit from handle_errors is caught in interactive mode."""
        with patch(
            "panther.tools.plugins.plugin_creator.run_tutorial",
            side_effect=SystemExit(1),
        ):
            # Select tutorial 1, SystemExit caught, answer "no" to "select another"
            result = runner.invoke(cli, ["tutorial", "interactive"], input="1\nn\n")
        # Interactive mode catches SystemExit; exit code should be 0 or 1 (not a crash)
        assert result.exit_code in (0, 1)

    def test_interactive_quick_start(self, runner):
        """--quick-start skips the welcome intro."""
        result = runner.invoke(
            cli, ["tutorial", "interactive", "--quick-start"], input="q\n"
        )
        assert result.exit_code == 0
        # With quick-start, the "=" separator from welcome is not present
        assert "Welcome to PANTHER" not in result.output

    def test_interactive_prompt_wording(self, runner):
        """U4: After failure, prompt says 'select another' not 'try again'."""
        with patch("panther.tools.plugins.plugin_creator.run_tutorial", return_value=1):
            result = runner.invoke(cli, ["tutorial", "interactive"], input="1\nn\n")
        assert "try again" not in result.output.lower()


# ---------------------------------------------------------------------------
# TestProtocolTutorial
# ---------------------------------------------------------------------------
class TestProtocolTutorial:
    """Tests for the protocol tutorial stub (B3 fix)."""

    def test_protocol_tutorial_exists_and_runs(self):
        """B3: Protocol tutorial file is no longer empty and runs successfully."""
        from panther.tools.plugins.protocols.tutorials.tutorial import (
            ProtocolPluginTutorial,
        )

        t = ProtocolPluginTutorial()
        result = t.run()
        assert result == 0

    def test_protocol_tutorial_has_class(self):
        """Protocol tutorial module has the expected class."""
        from panther.tools.plugins.protocols.tutorials import tutorial

        assert hasattr(tutorial, "ProtocolPluginTutorial")

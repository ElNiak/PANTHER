"""A command's machine-readable result is the only thing it writes to stdout.

Under ``--format json`` (and ``yaml`` for ``config schema``, ``simple`` for
``plugins list``), and for ``create template`` and ``config generate`` without
``--output``, stdout carries the result alone, so it parses. The banners, the
progress label, the ``-v``/``--debug`` notices and every log line, those of the
loggers made while the command runs included, go to stderr, where a terminal
still shows them. So do the questions of ``create template --interactive`` and
the traceback of a command that fails under ``--debug``, also when it fails because
stdout cannot be written. With no stderr they go nowhere. An empty JSON result is
``[]``.

The subprocess cases run ``python -m panther`` from the checkout the test
imports, each with fresh streams, HOME in ``tmp_path`` and Docker pointed at a
socket that does not exist. The in-process case invokes the command twice in
one process, so the second invoke re-points console handlers that are still
bound to the first invoke's closed streams.
"""

import json
import logging
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import click
import pytest
import yaml
from click.testing import CliRunner

import panther
from panther.cli.core.base import result_on_stdout
from panther.cli.core.main import cli
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins import plugin_manager
from panther.plugins.core.structures.plugin_metadata import PluginMetadata
from panther.plugins.plugin_manager import PluginManager

ROOT = Path(panther.__file__).resolve().parent.parent
DEAD_DOCKER = "unix:///nonexistent-panther-test.sock"
IVY_TESTER = ROOT / "panther/plugins/services/testers/panther_ivy"

#: Runs the command line that follows ``<object>`` and ``<member>``, whose
#: member raises an error when it is called.
FAILING_PANTHER = """
import pkgutil, sys
from panther.cli.core.main import main

def fail(*args, **kwargs):
    raise RuntimeError("the planted failure")

setattr(pkgutil.resolve_name(sys.argv[1]), sys.argv[2], fail)
sys.argv = ["panther", *sys.argv[3:]]
sys.exit(main())
"""


def run_panther(
    tmp_path,
    *arguments,
    answers=None,
    launcher=("-m", "panther"),
    stdout=subprocess.PIPE,
):
    """Run ``panther`` with the arguments and return the finished process.

    Args:
        tmp_path: The folder HOME points into.
        *arguments: The command line after ``panther``.
        answers: The text on stdin, or None to leave stdin as it is.
        launcher: The Python options that start the command line.
        stdout: Where stdout goes, or PIPE to return what is written there.

    Returns:
        The completed process, with stdout and stderr as text.
    """
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = dict(os.environ, DOCKER_HOST=DEAD_DOCKER, HOME=str(home))
    return subprocess.run(
        [sys.executable, *launcher, *arguments],
        cwd=ROOT,
        env=env,
        input=answers,
        stdout=stdout,
        stderr=subprocess.PIPE,
        text=True,
        timeout=300,
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ["plugins", "list", "--format", "json"],
        ["-v", "plugins", "list", "--format", "json"],
        ["--debug", "plugins", "list", "--format", "json"],
        ["plugins", "params", "picoquic", "--format", "json"],
        ["-v", "plugins", "params", "picoquic", "--format", "json"],
        ["-v", "tutorial", "list", "--format", "json"],
        ["-v", "create", "template", "experiment", "--format", "json"],
        ["config", "schema", "--format", "json"],
        ["config", "schema", "--format", "json", "--examples"],
        ["-v", "config", "list", "--format", "json"],
    ],
)
def test_json_result_parses_on_stdout(tmp_path, arguments):
    """Stdout holds one JSON document, whatever the command logs around it."""
    proc = run_panther(tmp_path, *arguments)

    assert proc.returncode == 0, proc.stderr
    assert isinstance(json.loads(proc.stdout), (list, dict)), proc.stdout


@pytest.mark.parametrize(
    "arguments",
    [
        ["config", "schema", "--format", "yaml"],
        ["config", "schema", "--format", "yaml", "--examples"],
        ["config", "generate", "--template", "basic"],
        ["-v", "config", "generate", "--template", "basic"],
        ["-v", "create", "template", "experiment"],
    ],
)
def test_yaml_result_parses_on_stdout(tmp_path, arguments):
    """Stdout holds one YAML mapping, whatever the command logs around it."""
    proc = run_panther(tmp_path, *arguments)

    assert proc.returncode == 0, proc.stderr
    assert isinstance(yaml.safe_load(proc.stdout), dict), proc.stdout


def test_plugins_list_json_sends_the_banner_and_log_lines_to_stderr(tmp_path):
    """The banner and the Docker builder's lines are on stderr, the list on stdout."""
    proc = run_panther(tmp_path, "plugins", "list", "--format", "json")

    assert proc.returncode == 0, proc.stderr
    listed = json.loads(proc.stdout)
    assert isinstance(listed, list) and listed
    assert "PANTHER Plugin Discovery" in proc.stderr
    assert "docker_builder" in proc.stderr


def test_verbose_notice_goes_to_stderr(tmp_path):
    """The root command's verbose notice is on stderr, never before the result."""
    proc = run_panther(tmp_path, "-v", "plugins", "list", "--format", "json")

    assert proc.returncode == 0, proc.stderr
    assert "Verbose mode enabled" in proc.stderr
    assert "Verbose mode enabled" not in proc.stdout


@pytest.mark.skipif(
    not (IVY_TESTER / "config_schema.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)
@pytest.mark.parametrize("flags", [[], ["--verbose"]], ids=["plain", "verbose"])
def test_ivy_run_test_names_the_picked_seed_on_stderr_alone(tmp_path, flags):
    """Without --seed a QUIC test gets a new one, which stderr always names.

    No checkout holds a compiled tester of this name, so nothing starts and the
    run fails; its result is still JSON.
    """
    test = tmp_path / "quic_server_test_of_no_model.ivy"
    test.write_text("#lang ivy1.7\n")
    command = ["ivy", "run-test", "--target", "host", "--protocol", "quic", test]
    proc = run_panther(tmp_path, *flags, *command)

    result = json.loads(proc.stdout)
    assert result["file"] == str(test)
    assert "seed" not in result
    line = r"^quic_server_test_of_no_model runs with the new random seed [1-9]\d*$"
    assert len(re.findall(line, proc.stderr, re.MULTILINE)) == 1, proc.stderr


def test_plugins_list_simple_prints_only_rows(tmp_path):
    """Under --format simple every stdout line is one ``name (type)`` row."""
    proc = run_panther(tmp_path, "plugins", "list", "--format", "simple")

    assert proc.returncode == 0, proc.stderr
    rows = proc.stdout.splitlines()
    assert rows
    assert [row for row in rows if not re.fullmatch(r"\S+ \(\S+\)", row)] == []
    assert "PANTHER Plugin Discovery" in proc.stderr


def test_plugins_list_simple_with_no_match_leaves_stdout_empty(tmp_path):
    """A simple listing that matches nothing names the filter on stderr only."""
    proc = run_panther(
        tmp_path,
        "plugins",
        "list",
        "--format",
        "simple",
        "--capability",
        "no_such_capability",
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    assert "No plugins match" in proc.stderr


def test_config_schema_unknown_section_writes_nothing_to_stdout(tmp_path):
    """An unknown --section under json stops with its error on stderr only."""
    proc = run_panther(
        tmp_path, "config", "schema", "--format", "json", "--section", "no_such"
    )

    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "Unknown section 'no_such'" in proc.stderr


def test_tutorial_list_json_with_no_match_prints_an_empty_array(tmp_path):
    """A JSON tutorial list that matches nothing is ``[]``, the warning on stderr."""
    proc = run_panther(
        tmp_path, "tutorial", "list", "--format", "json", "--level", "advanced"
    )

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == []
    assert "No tutorials found" in proc.stderr


def test_config_list_json_with_no_files_prints_an_empty_array(tmp_path):
    """A JSON config list of a folder without configurations is ``[]``."""
    empty = tmp_path / "empty"
    empty.mkdir()
    proc = run_panther(tmp_path, "config", "list", "--format", "json", "-d", empty)

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == []


@pytest.mark.parametrize(
    "owner, member, arguments",
    [
        (
            "panther.core.utils.file_utils:ConfigurationLoader",
            "list_configs_recursive",
            ["config", "list", "--format", "json"],
        ),
        (
            "panther.config.core.models:ExperimentConfig",
            "model_json_schema",
            ["config", "schema", "--format", "json"],
        ),
        (
            "panther.cli.commands.config",
            "result_on_stdout",
            ["config", "generate"],
        ),
        ("json", "dumps", ["tutorial", "list", "--format", "json"]),
        (
            "yaml",
            "safe_load",
            ["create", "template", "service", "--format", "json"],
        ),
    ],
    ids=["config list", "config schema", "generate", "tutorial list", "template"],
)
def test_a_failure_under_debug_writes_nothing_to_stdout(
    tmp_path, owner, member, arguments
):
    """A command that fails under --debug tells its traceback on stderr alone."""
    proc = run_panther(
        tmp_path,
        "--debug",
        *arguments,
        launcher=("-c", FAILING_PANTHER, owner, member),
    )

    assert proc.returncode == 1, proc.stderr
    assert proc.stdout == ""
    assert "Traceback (most recent call last)" in proc.stderr
    assert "RuntimeError: the planted failure" in proc.stderr


@pytest.fixture
def dead_stdout(request, tmp_path):
    """Yield a file descriptor that refuses each write, of the kind asked for.

    It is a pipe whose reader has gone, or a file opened for reading alone, which
    stands for a full disk. A small result stays in the buffer of either.
    """
    if request.param == "reader gone":
        reader, descriptor = os.pipe()
        os.close(reader)
    else:
        unwritable = tmp_path / "unwritable"
        unwritable.touch()
        descriptor = os.open(unwritable, os.O_RDONLY)
    yield descriptor
    os.close(descriptor)


@pytest.mark.parametrize(
    "dead_stdout, arguments, told",
    [
        ("reader gone", ["tutorial", "list", "--format", "json"], "base - ❌ Error: "),
        (
            "takes no byte",
            ["tutorial", "list", "--format", "json"],
            "base - ❌ Error: ",
        ),
        ("takes no byte", ["completion", "bash"], "main - ❌ Fatal error: "),
    ],
    ids=["reader gone", "takes no byte", "takes no byte, told by main"],
    indirect=["dead_stdout"],
)
def test_a_result_that_cannot_be_written_is_told_under_debug(
    tmp_path, dead_stdout, arguments, told
):
    """The error is one log line with its own traceback, and the status is 1."""
    proc = run_panther(tmp_path, "--debug", *arguments, stdout=dead_stdout)

    assert proc.returncode == 1, proc.stderr
    assert proc.stderr.count(f"{told}[Errno ") == 1, proc.stderr
    assert proc.stderr.count("Traceback (most recent call last)") == 1, proc.stderr
    assert "Logging error" not in proc.stderr


def test_a_failure_with_stdout_closed_is_told_under_debug(tmp_path):
    """With ``sys.stdout`` None, as under ``>&-`` in a shell, the error is told too."""
    proc = run_panther(
        tmp_path,
        *["--debug", "tutorial", "list", "--format", "json"],
        launcher=(
            "-c",
            f"import sys; sys.stdout = None\n{FAILING_PANTHER}",
            *["json", "dumps"],
        ),
    )

    assert proc.returncode == 1, proc.stderr
    assert proc.stdout == ""
    assert proc.stderr.count("base - ❌ Error: the planted failure") == 1, proc.stderr
    assert proc.stderr.count("Traceback (most recent call last)") == 1, proc.stderr


@pytest.mark.parametrize("output_format", ["yaml", "json"])
@pytest.mark.parametrize(
    "template_type, questions",
    [
        (
            "experiment",
            [
                "Experiment name",
                "Protocol",
                "Server implementation",
                "Client implementation",
            ],
        ),
        ("service", ["Service name", "Service type", "Description"]),
        ("environment", ["Environment name", "Environment type", "Description"]),
    ],
)
def test_interactive_template_asks_on_stderr(
    tmp_path, template_type, questions, output_format
):
    """Taking every default gives the stdout of a run that asks nothing."""
    command = ["create", "template", template_type, "--format", output_format]
    plain = run_panther(tmp_path, *command)
    asked = run_panther(
        tmp_path, *command, "--interactive", answers="\n" * len(questions)
    )

    assert plain.returncode == 0, plain.stderr
    assert asked.returncode == 0, asked.stderr
    assert asked.stdout == plain.stdout
    assert [name for name in questions if f"{name} " not in asked.stderr] == []


def test_a_refused_answer_is_told_on_stderr(tmp_path):
    """An answer that is no choice is refused on stderr, and asked again."""
    proc = run_panther(
        tmp_path,
        *["create", "template", "service", "--interactive", "--format", "json"],
        answers="svc\nneither\ntester\ntext\n",
    )

    assert proc.returncode == 0, proc.stderr
    template = json.loads(proc.stdout)
    assert (template["name"], template["type"]) == ("svc", "tester")
    assert "'neither' is not one of" in proc.stderr
    assert proc.stderr.count("Service type ") == 2


def test_interactive_template_to_a_file_asks_on_stdout(tmp_path):
    """With --output the questions stay on stdout, and the file has the answers."""
    written = tmp_path / "service.yaml"
    proc = run_panther(
        tmp_path,
        *["create", "template", "service", "--interactive", "--output", str(written)],
        answers="svc\niut\ntext\n",
    )

    assert proc.returncode == 0, proc.stderr
    assert "Service name " in proc.stdout
    assert yaml.safe_load(written.read_text())["name"] == "svc"


def test_a_failing_template_with_no_stderr_leaves_stdout_empty(capsys, monkeypatch):
    """With ``sys.stderr`` None, the traceback of --debug is not on stdout either."""

    def fail(*_args):
        raise RuntimeError("the planted failure")

    monkeypatch.setattr(yaml, "safe_load", fail)
    monkeypatch.setattr(sys, "stderr", None)
    capsys.readouterr()

    with pytest.raises(SystemExit) as ended:
        cli.main(
            ["--debug", "create", "template", "service", "--format", "json"],
            prog_name="panther",
            standalone_mode=False,
        )

    assert ended.value.code == 1
    assert capsys.readouterr().out == ""


def test_a_second_invoke_in_one_process_keeps_stdout_for_the_list(monkeypatch):
    """The second in-process invoke exits 0 and its stdout is the JSON list."""
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER)
    results = []
    for _ in range(2):
        PluginManager.reset_singleton()
        DockerBuilder.reset_singleton()
        try:
            results.append(
                CliRunner().invoke(cli, ["plugins", "list", "--format", "json"])
            )
        finally:
            PluginManager.reset_singleton()
            DockerBuilder.reset_singleton()

    second = results[1]
    assert second.exit_code == 0, (second.output, second.exception)
    assert isinstance(json.loads(second.stdout), list)


def _drop_handlers(*names):
    """Remove and close every handler of the named loggers."""
    for name in names:
        logger = logging.getLogger(name)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_with_no_stderr_log_lines_go_nowhere_and_stdout_holds_the_result(
    capsys, monkeypatch
):
    """With ``sys.stderr`` None, no logger writes beside the result on stdout.

    One logger was made before the block, one before it while there was no
    stdout, so that it follows the console, and one is made inside it. The
    last one writes to stdout again after the block.
    """
    earlier, following, inside = (
        f"no_stderr_probe.{kind}_{uuid.uuid4().hex}"
        for kind in ("earlier", "following", "inside")
    )
    after = f"line after the block {uuid.uuid4().hex}"
    monkeypatch.setattr(sys, "stderr", None)
    LoggerFactory.get_logger(earlier)
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", None)
        LoggerFactory.get_logger(following)
    capsys.readouterr()
    try:
        with result_on_stdout(True):
            for name in (earlier, following, inside):
                LoggerFactory.get_logger(name).error("line inside the block")
            click.echo("the result")
        assert capsys.readouterr().out == "the result\n"

        logging.getLogger(inside).error(after)
        assert capsys.readouterr().out.count(after) == 1
    finally:
        _drop_handlers(earlier, following, inside)


@pytest.mark.parametrize(
    "output_format, expected",
    [("json", ["fake_iut"]), ("simple", "fake_iut (iut)\n")],
)
def test_plugins_list_with_no_stderr_writes_only_the_list(
    output_format, expected, capsys, monkeypatch
):
    """With ``sys.stderr`` None, neither the progress label nor a log line is in it.

    The plugin scan is a stand-in that logs an error through a new logger.
    """
    name = f"no_stderr_probe.scan_{uuid.uuid4().hex}"

    class LoggingScan:
        """Stand in for the plugin manager: log one line, then list one plugin."""

        def __init__(self):
            LoggerFactory.get_logger(name).error("line from the plugin scan")
            self.plugin_factory = SimpleNamespace(get_cached_classes=dict)

        def discover_plugins(self):
            """Find nothing on disk."""

        def get_plugins_by_type(self, plugin_type):
            """List the one plugin under its type."""
            if plugin_type != "iut":
                return []
            return [PluginMetadata(name="fake_iut", type="iut", path=Path("fake"))]

    monkeypatch.setattr(plugin_manager, "PluginManager", LoggingScan)
    monkeypatch.setattr(sys, "stderr", None)
    capsys.readouterr()
    try:
        cli.main(
            ["plugins", "list", "--format", output_format],
            prog_name="panther",
            standalone_mode=False,
        )

        out = capsys.readouterr().out
        if output_format == "json":
            assert [plugin["name"] for plugin in json.loads(out)] == expected
        else:
            assert out == expected
    finally:
        _drop_handlers(name)

"""A phase command the entrypoint writes inside double quotes keeps it parsable.

The command validator lets a double quote inside single quotes through. The
Docker Compose entrypoint writes some phase commands inside double-quoted
strings: the log line of a command with '&&', and the function-definition
branch's lookup of the function's name. Each escapes the command, so bash
still parses the entrypoint, the log line prints the command as written, and
the lookup reads the function's name.

A command goes to the entrypoint's command runner as written, so bash parses
it once, where the runner runs it: in a variable assignment or a shell
builtin, a quoted apostrophe prints and a quoted space stays inside the value.

The runner's child bash inherits the environment and then sources ~/.bashrc, so
a phase command reads each other variable as the entrypoint holds it: the
runner saves the environment to a file, but does not source that file.

Docker Compose renders the entrypoint; the rendered lines run in the host's
bash, and no container starts. The command runner's lines run with /app/logs
moved under the test's directory.
"""

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
    BASH is None, reason="the entrypoint's lines run in bash"
)

AND_COMMAND = "printf %s 'say \"hi' && true"
AND_LOG = "Executing command with && operator: "
FUNCTION = "say_hi() {\n  printf '%s\\n' 'say \"hi'\n}"
NAME_LOOKUP_START = "FUNC_NAME=$(echo "
NAME_LOOKUP_END = "| xargs)"
# The entrypoint's command runner and the function it reports with.
RUNNER_FUNCTIONS = ("report_exit", "execute_with_error_tracking")
# The pre-run phase: from its directory's line to the first line after it.
PRE_RUN_START = 'PHASE_DIR="/app/logs/pre-run"'
PRE_RUN_END = (
    "# Execution environment wrapper file (created by execution environments if "
    "needed)"
)
# The line the runner writes to stdout.log before and after a command's output.
OUTPUT_EDGE = "-" * 40


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


class Service:
    """A service manager with the members the entrypoint render reads."""

    def __init__(self, pre_run):
        self.service_name = "picoquic_client"
        self.implementation_name = "picoquic"
        self.environments = {}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": pre_run,
            "post_run_cmds": [],
            "run_cmd": {
                "command_binary": "/bin/true",
                "command_args": "",
                "timeout": None,
                "environment": {},
            },
        }

    def is_tester(self):
        return False


def render(tmp_path, pre_run):
    """Render the service's entrypoint the way the compose environment does.

    Returns:
        The rendered entrypoint's lines, cut at each newline only.
    """
    out = tmp_path / "render"
    out.mkdir()
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    service = Service(pre_run)
    env.services_managers = [service]
    env.initialize(None, out, events, None)
    script = out / "entrypoint.sh"
    env.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(out), "log_dir": str(out / "logs")},
        "run_timestamp",
        script,
        out / "entrypoint_template.sh",
    )
    return script.read_bytes().decode().split("\n")


def run_pre_run_phase(tmp_path, lines, variables=None, bashrc=None):
    """Run the rendered pre-run phase with the entrypoint's own command runner.

    /app/logs moves under tmp_path. The runner's child bash inherits the
    environment and then sources ~/.bashrc, so the phase runs with only PATH, a
    home under tmp_path and the variables the test adds. log is exported, as
    the entrypoint exports it.

    Args:
        tmp_path: A directory for the logs and the script.
        lines: The rendered entrypoint's lines.
        variables: More variables of the script's process environment, where an
            image's ENV values stand, or None.
        bashrc: The text of the home's .bashrc, or None for no such file.

    Returns:
        The lines the phase's commands wrote to the phase's stdout log.
    """
    runner = []
    for name in RUNNER_FUNCTIONS:
        start = lines.index(f"{name}() {{")
        runner += lines[start : lines.index("}", start) + 1]
    start = lines.index(PRE_RUN_START)
    phase = lines[start : lines.index(PRE_RUN_END, start)]
    logs = tmp_path / "logs"
    logs.mkdir()
    if bashrc is not None:
        (tmp_path / ".bashrc").write_text(bashrc)
    script = tmp_path / "phase.sh"
    script.write_text(
        (
            'log() { echo "$*"; }\nexport -f log\n' + "\n".join(runner + phase) + "\n"
        ).replace("/app/logs", str(logs))
    )
    subprocess.run(
        [BASH, str(script)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PATH": os.pathsep.join([os.path.dirname(BASH), "/usr/bin", "/bin"]),
            "HOME": str(tmp_path),
            **(variables or {}),
        },
        timeout=60,
        check=False,
    )
    return (logs / "pre-run" / "stdout.log").read_bytes().decode().split("\n")


def command_output(stdout_lines):
    """Return all the text the phase's one command wrote to its stdout."""
    edges = [i for i, line in enumerate(stdout_lines) if line == OUTPUT_EDGE]
    assert len(edges) == 2, stdout_lines
    return "\n".join(stdout_lines[edges[0] + 1 : edges[1]])


def run_bash(tmp_path, lines, *options):
    """Run lines in bash, after a log function that prints its arguments."""
    script = tmp_path / "lines.sh"
    script.write_text('log() { echo "$*"; }\n' + "\n".join(lines) + "\n")
    return subprocess.run(
        ["bash", *options, str(script)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
        check=False,
    )


def test_the_entrypoint_of_an_and_command_with_a_quoted_double_quote_parses(
    tmp_path,
):
    lines = render(tmp_path, [AND_COMMAND])

    assert run_bash(tmp_path, lines, "-n").returncode == 0


def test_an_and_command_with_a_quoted_double_quote_is_logged_as_written(tmp_path):
    lines = render(tmp_path, [AND_COMMAND])
    log_lines = [line for line in lines if line.startswith(f'log "{AND_LOG}')]
    assert len(log_lines) == 1, lines

    result = run_bash(tmp_path, log_lines)

    assert result.stdout.splitlines() == [AND_LOG + AND_COMMAND], result.stderr


def test_the_entrypoint_of_a_function_with_a_quoted_double_quote_parses(tmp_path):
    lines = render(tmp_path, [FUNCTION])

    assert run_bash(tmp_path, lines, "-n").returncode == 0


def test_a_function_with_a_quoted_double_quote_has_its_name_read(tmp_path):
    lines = render(tmp_path, [FUNCTION])
    start = next(
        i for i, line in enumerate(lines) if line.startswith(NAME_LOOKUP_START)
    )
    end = next(
        i for i in range(start, len(lines)) if lines[i].endswith(NAME_LOOKUP_END)
    )

    result = run_bash(tmp_path, [*lines[start : end + 1], 'echo "[$FUNC_NAME]"'])

    assert result.stdout.splitlines() == ["[say_hi]"], result.stderr


@pytest.mark.parametrize(
    ("command", "logged", "printed"),
    [
        pytest.param(
            'echo "it\'s"',
            "Executing shell builtin: ",
            "it's",
            id="apostrophe-in-double-quotes",
        ),
        pytest.param(
            'G="a b"; echo "[$G]"',
            "Executing variable assignment: ",
            "[a b]",
            id="assignment-read-back",
        ),
    ],
)
def test_a_builtin_or_assignment_runs_as_written(tmp_path, command, logged, printed):
    lines = render(tmp_path, [command])
    assert [line for line in lines if line.startswith(f'log "{logged}')], lines

    assert printed in run_pre_run_phase(tmp_path, lines)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("a;echo X", id="semicolon"),
        pytest.param("a&echo X", id="ampersand"),
        pytest.param("$(echo X >&2)", id="command-substitution"),
        pytest.param("`echo X >&2`", id="backquotes"),
        pytest.param("a\necho X", id="newline"),
        pytest.param("a\\b", id="backslash"),
        pytest.param("$HOME/x", id="variable-reference"),
        pytest.param("~/x", id="tilde"),
        pytest.param('[{"name":"x"}]', id="json"),
    ],
)
def test_a_phase_command_reads_a_variable_as_the_entrypoint_holds_it(tmp_path, value):
    lines = render(tmp_path, ["printenv PROBE"])

    stdout = run_pre_run_phase(tmp_path, lines, variables={"PROBE": value})

    assert command_output(stdout) == value


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("hello world", id="words"),
        pytest.param('[{"name": "x", "url": "y"}]', id="json-with-spaces"),
    ],
)
def test_a_value_with_spaces_logs_no_error_before_a_phase_command(tmp_path, value):
    # The home has an empty .bashrc: sourcing a missing one logs an error too.
    lines = render(tmp_path, ["printenv PROBE"])

    stdout = run_pre_run_phase(tmp_path, lines, variables={"PROBE": value}, bashrc="")

    assert command_output(stdout) == value
    stderr = (tmp_path / "logs" / "pre-run" / "stderr.log").read_text().splitlines()
    assert len(stderr) == 1, stderr
    assert stderr[0].endswith("=== Starting PRE_RUN phase ===")


def test_a_variable_the_bashrc_exports_reaches_a_phase_command(tmp_path):
    lines = render(tmp_path, ["printenv FROM_BASHRC"])

    stdout = run_pre_run_phase(tmp_path, lines, bashrc="export FROM_BASHRC='a b'\n")

    assert command_output(stdout) == "a b"


def test_an_exported_function_runs_in_a_phase_command(tmp_path):
    lines = render(tmp_path, ["true; log carried"])

    stdout = run_pre_run_phase(tmp_path, lines)

    assert command_output(stdout) == "carried"


def test_the_environment_file_of_a_phase_command_holds_each_variable(tmp_path):
    lines = render(tmp_path, ["printenv PROBE"])

    run_pre_run_phase(tmp_path, lines, variables={"PROBE": "hello world"})

    saved = (tmp_path / "logs" / "pre-run" / "cmd-1-env.env").read_text()
    assert "PROBE=hello world" in saved.splitlines()

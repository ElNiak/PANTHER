"""A phase command that ends in '&' runs in the background in the entrypoint.

Docker Compose renders the entrypoint; its pre-run phase runs in the host's bash
with the entrypoint's own command runner, and no container starts. The first
command of the phase waits for a line that only the second one writes, and the
second one for the answer, so the phase ends well only when both run at once.
"""

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from panther.core.command_processor import ShellCommand
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="the entrypoint runs in bash")

# Each script opens its named pipe both ways, which waits for no other end, so
# the time limit of its read holds.
ANSWER = "read -r -t 10 line <> there && echo yes > back\n"
ASK = "exec 3<> there\necho ready >&3\nread -r -t 10 line <> back\n"
FUNCTION = "answer_one() {\n  " + ANSWER.strip() + "\n}"
# The entrypoint's command runner and the function it reports with.
RUNNER_FUNCTIONS = ("report_exit", "execute_with_error_tracking")
# The pre-run phase: from its directory's line to the first line after it.
PRE_RUN_START = 'PHASE_DIR="/app/logs/pre-run"'
PRE_RUN_END = (
    "# Execution environment wrapper file (created by execution environments if "
    "needed)"
)


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def render(tmp_path, pre_run):
    """Return the entrypoint of a service with these pre-run commands."""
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
    run_cmd = {
        "command_binary": "/bin/true",
        "command_args": "",
        "timeout": None,
        "environment": {},
    }
    service = SimpleNamespace(
        service_name="picoquic_client",
        implementation_name="picoquic",
        environments={},
        volumes=[],
        service_config_to_test=SimpleNamespace(ports=[]),
        run_cmd={"pre_run_cmds": pre_run, "run_cmd": run_cmd},
        is_tester=lambda: False,
    )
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
    return script


def run_pre_run_phase(tmp_path, script):
    """Run the pre-run phase of an entrypoint, with /app/logs under tmp_path."""
    lines = script.read_text().split("\n")
    runner = []
    for name in RUNNER_FUNCTIONS:
        start = lines.index(f"{name}() {{")
        runner += lines[start : lines.index("}", start) + 1]
    start = lines.index(PRE_RUN_START)
    phase = lines[start : lines.index(PRE_RUN_END, start)]
    text = "\n".join(['log() { echo "$*"; }', *runner, *phase, "echo PHASE ENDED"])
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "phase.sh").write_text(text.replace("/app/logs", str(logs)) + "\n")
    return subprocess.run(
        [BASH, "phase.sh"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    "commands",
    [
        pytest.param(["bash answer.sh &"], id="command"),
        pytest.param(["bash answer.sh&"], id="command-touching-it"),
        pytest.param(["./answer.sh &"], id="one-word"),
        pytest.param(["./answer.sh&"], id="one-word-touching-it"),
        pytest.param(["true && bash answer.sh &"], id="and-list"),
        pytest.param([". ./answer.sh &"], id="shell-builtin"),
        pytest.param(["bash 'answer.sh' \"now\" &"], id="both-kinds-of-quotes"),
        pytest.param(["for i in 1; do", "bash answer.sh &", "done"], id="in-a-loop"),
        pytest.param(["for i in 1; do", "bash answer.sh", "done &"], id="whole-loop"),
        # The '(' keeps bash before 4 from reading the pattern's ')' as the end of
        # the '$( )' that holds the command's text.
        pytest.param(
            ["case b in", "(b) bash answer.sh &", ";;", "esac"], id="in-a-case-arm"
        ),
        pytest.param(
            [ShellCommand("bash answer.sh &", is_critical=False)], id="non-critical"
        ),
        pytest.param([FUNCTION, "answer_one &"], id="function"),
        pytest.param([FUNCTION, "answer_one&"], id="function-touching-it"),
        pytest.param(
            [FUNCTION, ShellCommand("answer_one &", is_function_call=True)],
            id="function-marked-as-a-call",
        ),
        pytest.param(
            [
                ShellCommand(
                    "export PATH=$PWD:$PATH", is_environment_variable_assignment=True
                ),
                "answer.sh &",
            ],
            id="program-on-the-search-path",
        ),
    ],
)
def test_the_next_command_starts_while_it_runs(tmp_path, commands):
    """The entrypoint parses, and the phase goes on beside the first command."""
    os.mkfifo(tmp_path / "there")
    os.mkfifo(tmp_path / "back")
    for name, text in (("answer.sh", ANSWER), ("ask.sh", ASK)):
        (tmp_path / name).write_text(f"#!/bin/bash\n{text}")
        (tmp_path / name).chmod(0o755)
    script = render(tmp_path, [*commands, "bash ask.sh"])

    read = subprocess.run(
        [BASH, "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert read.returncode == 0, read.stderr

    result = run_pre_run_phase(tmp_path, script)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.endswith("PHASE ENDED\n")


def test_a_name_that_nothing_has_does_not_end_the_phase(tmp_path):
    """The name is run as a command, whose status 127 no one sees."""
    script = render(tmp_path, ["no_such_name_here &", "true"])

    result = run_pre_run_phase(tmp_path, script)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "running it as a command: no_such_name_here &\n" in result.stdout
    assert result.stdout.endswith("PHASE ENDED\n")


@pytest.mark.parametrize(
    "call",
    [
        pytest.param("fails", id="call"),
        pytest.param(
            ShellCommand("fails \\&", is_function_call=True), id="escaped-ampersand"
        ),
        pytest.param(
            ShellCommand("fails z \\", is_function_call=True), id="final-backslash"
        ),
        pytest.param(
            ShellCommand("fails z # note", is_function_call=True), id="comment"
        ),
    ],
)
def test_a_failing_function_in_the_foreground_ends_the_phase(tmp_path, call):
    """A call without a background sign keeps its status and stops the phase."""
    script = render(tmp_path, ["fails() {\n  return 7\n}", call, "true"])

    result = run_pre_run_phase(tmp_path, script)

    assert result.returncode == 7, result.stdout + result.stderr
    assert "PHASE ENDED" not in result.stdout

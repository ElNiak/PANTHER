"""A service whose strace or gdb is missing runs without it, after a WARNING.

The configured binary may be missing from the service's image. The setup step
that looks for it still ends with status 0, so the pre-run phase goes on, and
the entrypoint then finds the wrapper's binary missing, warns, and runs the
bare service. That holds with no time limit, strace's default, and with one,
gdb's default, where the wrapper starts with ``timeout N``. Docker Compose
renders the entrypoint from the commands the real environment gave the service;
its pre-run phase and the step that applies the wrapper are run in bash, with
its own command runner and stand-in binaries, since no container starts.
"""

import os
import re
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.command_processor import ShellCommand
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import GdbEnvironment
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

SERVICE_COMMAND = "picoquicdemo -p 4443"
# The entrypoint's own functions that run a phase's commands.
COMMAND_RUNNER = ("report_exit() {", "execute_with_error_tracking() {")
PRE_RUN_START = 'log "Executing pre-run commands..."'
PRE_RUN_END = "# Execute the main command if provided"
STEP_START = "# Execute the command if available"
STEP_END = "# Use runtime phase directory for main command output"

TOOLS = {
    "strace": lambda binary, limit, output_dir: StraceEnvironment(
        StraceConfig(strace_binary=binary, timeout=limit),
        output_dir,
        "execution_environment",
        "strace",
        EventManager(),
    ),
    "gdb": lambda binary, limit, output_dir: GdbEnvironment(
        GdbConfig(gdb_binary=binary, execution_timeout=limit),
        output_dir,
        "execution_environment",
        "gdb",
        EventManager(),
    ),
}


# Each tool with no time limit of its own, then with one, in seconds; 300 is
# gdb's default.
TOOLS_AND_LIMITS = [("strace", 0), ("gdb", 0), ("strace", 30), ("gdb", 300)]


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


class Service:
    """A service manager with the members the two environments read."""

    def __init__(self):
        self.service_name = "server"
        self.implementation_name = "picoquic"
        self.role = ProtocolRole.SERVER
        self.environments = {}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(
            ports=[], implementation=SimpleNamespace()
        )
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [ShellCommand("echo 'pre-run'", is_critical=True)],
            "post_run_cmds": [],
            "run_cmd": {
                "working_dir": "/app",
                "command_binary": "picoquicdemo",
                "command_args": "-p 4443",
                "timeout": None,
                "command_env": {},
            },
        }

    def is_tester(self):
        return False


def _render_entrypoint(tmp_path, service):
    """Render the service's entrypoint the way the compose environment does."""
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [service]
    env.initialize(None, tmp_path, events, None)
    script = tmp_path / "entrypoint_server.sh"
    env.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(tmp_path), "log_dir": str(tmp_path / "logs")},
        "run_timestamp",
        script,
        tmp_path / "entrypoint_template.sh",
    )
    return script.read_text()


def _pre_run_and_command_step(script_text):
    """Cut the command runner, the pre-run phase and the step that wraps the command."""
    lines = script_text.splitlines()
    functions = []
    for opening in COMMAND_RUNNER:
        start = lines.index(opening)
        functions += lines[start : lines.index("}", start) + 1]
    pre_run = lines[lines.index(PRE_RUN_START) : lines.index(PRE_RUN_END)]
    full_cmd = next(line for line in lines if re.match(r'FULL_CMD="[^$]', line))
    start = next(i for i, line in enumerate(lines) if line.startswith(STEP_START))
    end = next(i for i, line in enumerate(lines) if line.strip() == STEP_END)
    return "\n".join([*functions, *pre_run, full_cmd, *lines[start:end]])


def _run_service_under(tmp_path, tool, binary, limit):
    """Run the service with tool, set up with binary and limit, wrapped around it.

    Returns:
        The bash result, and the calls of the stand-in binaries in order.
    """
    service = Service()
    TOOLS[tool](binary, limit, str(tmp_path / "out")).setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="ts1",
        plugin_manager=MagicMock(),
    )
    step = _pre_run_and_command_step(_render_entrypoint(tmp_path, service))

    # The container's folders are read from the run's folder by relative paths,
    # which hold no space even when pytest's folder does.
    run = tmp_path / "run"
    for folder in ("bin", "tools", "home", "logs/pre-run"):
        (run / folder).mkdir(parents=True)
    for stand_in in (run / "bin" / "picoquicdemo", run / "tools" / tool):
        stand_in.write_text(f'#!/bin/bash\necho "{stand_in.name} $*" >> "$CALLS"\n')
        stand_in.chmod(0o755)
    # The tool's own time limit: a stand-in, since not every machine has timeout.
    timeout = run / "bin" / "timeout"
    timeout.write_text('#!/bin/bash\necho "timeout $1" >> "$CALLS"\nshift\nexec "$@"\n')
    timeout.chmod(0o755)
    (run / "home" / ".bashrc").write_text("")
    script = run / "step.sh"
    script.write_text(
        'log() { echo "$*"; }\n'
        + step.replace("/app/logs", "logs")
        # The step stops inside the "is there a command" branch: close it.
        + "\nfi\n"
        + 'bash -c "$WRAPPED_CMD"\n'
    )
    calls = run / "calls.txt"
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=run,
        # The command runner saves its environment to the logs folder, so it
        # gets only what the run needs, not the test process's own.
        env={
            "PATH": f"{run / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(run / "home"),
            "CALLS": str(calls),
        },
        check=False,
    )
    return result, calls.read_text().splitlines() if calls.exists() else []


def _warnings(result):
    """Return the run's WARNING lines."""
    return [line for line in result.stdout.splitlines() if "WARNING" in line]


@pytest.mark.parametrize("tool, limit", TOOLS_AND_LIMITS)
def test_a_missing_tool_is_warned_about_and_the_service_runs_bare(
    tmp_path, tool, limit
):
    binary = f"/nonexistent/{tool}"

    result, calls = _run_service_under(tmp_path, tool, binary, limit)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _warnings(result) == [
        f"WARNING: Wrapper binary '{binary}' not found. "
        "Falling back to direct execution."
    ]
    assert calls == [SERVICE_COMMAND]


@pytest.mark.parametrize("tool, limit", TOOLS_AND_LIMITS)
def test_a_present_tool_wraps_the_service_without_a_warning(tmp_path, tool, limit):
    result, calls = _run_service_under(tmp_path, tool, f"tools/{tool}", limit)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _warnings(result) == []
    # The setup step asks the tool for its version, then the tool gets the
    # service's command, behind its own time limit when it has one; its stand-in
    # does not start it
    assert calls[:-1] == [f"{tool} --version", *([f"timeout {limit}"] * bool(limit))]
    assert calls[-1].startswith(f"{tool} ")
    assert calls[-1].endswith(f" {SERVICE_COMMAND}")

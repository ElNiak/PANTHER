"""A service's run timeout bounds the whole wrapped command, not the service inside it.

Docker Compose renders the entrypoint that substitutes the service command for
the ``"$@"`` of an execution environment's wrapper. The wrapper receives the bare
service command, and ``timeout`` runs in front of the wrapped command. Only the
rendered lines that apply the wrapper and the timeout are run, in bash, with
stand-in binaries for ``timeout``, the wrapper and the service, since no
container starts. ``timeout`` receives the run timeout as one word, whatever it
holds, and a wrapper whose program is missing is left out, also when the
wrapper starts with its own ``timeout N``.

The entrypoint also removes the wrapper file an earlier run left in a reused log
directory before the pre-run phase, and its status check calls a 124 or 137 a
timeout only once the command has run for the run timeout, read as GNU
``timeout`` reads it. The status check tests run the rendered lines from the
command step through the status check on a stand-in clock that the service
moves on. For a server, the readiness wait's pauses move the clock on instead,
and the server's run time ends where the wait saw it end. Two tests run the
real GNU ``timeout`` where the machine has it.
"""

import contextlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from panther.config.core.models import ProtocolRole
from panther.core.command_processor import ShellCommand
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.command_generation_utils import (  # noqa: E501
    create_execution_environment_builder,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

STEP_START = "# Execute the command if available"
STEP_END = "# Use runtime phase directory for main command output"
STATUS_START = "if [[ $RUN_STATUS -ne 0 ]]; then"
# The entrypoint's lines from its first build phase to the wrapper file's check.
SETUP_START = 'log "Executing pre-compilation commands..."'
SETUP_END = "# Execute the main command if provided"
SERVICE_COMMAND = "picoquicdemo -p 4443"
WRAPPER_FILE = "/app/logs/server_exec_env_wrappers.txt"
# One generated wrapper-file write: its comment line through the heredoc's EOF.
WRAPPER_WRITE_BLOCK = re.compile(
    r"# Write \w+ wrapper to wrapper file for server\n.*?\nEOF\n", re.S
)
REAL_DATE = shutil.which("date")
REAL_SLEEP = shutil.which("sleep")
# The rendered socket check the server readiness wait calls.
PORT_CHECK_START = "port_bound() {"
# The stand-in clock starts nine tenths into a second, in nanoseconds.
CLOCK_START = 1_700_000_000_900_000_000

# Each stand-in records how it was called, then runs the rest of its arguments.
STAND_INS = {
    # Like the real timeout, it exits 125 when no command follows the limit.
    "timeout": (
        'echo "timeout $*" >> "$CALLS"\nshift\n[ $# -gt 0 ] || exit 125\nexec "$@"\n'
    ),
    "fakewrap": 'echo "fakewrap $*" >> "$CALLS"\nshift\nexec "$@"\n',
    "picoquicdemo": 'echo "picoquicdemo $*" >> "$CALLS"\n',
}

# The stand-ins of a run on the stand-in clock, a file of nanoseconds: date
# reads it, and the service moves it on by RUNS_FOR_NS and exits ENDS_WITH.
# timeout runs the service at once: the service's own exit stands for the run
# timeout's or an earlier one. Like the real timeout, it exits 125 without
# running the service for a value it refuses, one of TIMEOUT_REFUSES. Asked for
# %N, date prints nanoseconds, or with DATE_N set it acts as a date without %N:
# "literal" prints the seconds and a literal N, "dropped" only the seconds.
CLOCK_STAND_INS = {
    "date": (
        'now=$(cat "$CLOCK")\n'
        "seconds=$(( now / 1000000000 ))\n"
        'case "$1:${DATE_N:-}" in\n'
        '  +%s%N:literal) echo "${seconds}N" ;;\n'
        '  +%s%N:dropped) echo "$seconds" ;;\n'
        '  +%s%N:) echo "$now" ;;\n'
        '  +%s:*) echo "$seconds" ;;\n'
        f'  *) exec "{REAL_DATE}" "$@" ;;\n'
        "esac\n"
    ),
    "picoquicdemo": (
        'echo $(( $(cat "$CLOCK") + RUNS_FOR_NS )) > "$CLOCK.$$"\n'
        'mv "$CLOCK.$$" "$CLOCK"\n'
        'exit "$ENDS_WITH"\n'
    ),
    "timeout": (
        "for refused in $TIMEOUT_REFUSES; do\n"
        '  if [[ "$1" == "$refused" ]]; then exit 125; fi\n'
        "done\n"
        'shift\nexec "$@"\n'
    ),
    "setsid": 'exec "$@"\n',
}
# A server's run on the stand-in clock: each pause of the readiness wait sleeps
# for real, briefly, then moves the clock on by half a second, as the real one
# would. The server never writes the clock: it waits, with the real sleep, until
# the clock has moved RUNS_FOR_NS from CLOCK_START, where the run started, then
# exits ENDS_WITH, however late it started itself.
SERVER_CLOCK_STAND_INS = {
    **CLOCK_STAND_INS,
    "sleep": (
        f'"{REAL_SLEEP}" 0.01\n'
        'echo $(( $(cat "$CLOCK") + 500000000 )) > "$CLOCK.$$"\n'
        'mv "$CLOCK.$$" "$CLOCK"\n'
    ),
    "picoquicdemo": (
        f'while (( $(cat "$CLOCK") - {CLOCK_START} < RUNS_FOR_NS )); do\n'
        f'  "{REAL_SLEEP}" 0.01\n'
        "done\n"
        'exit "$ENDS_WITH"\n'
    ),
}
# The run timeouts of these tests that the real timeout refuses (status 125).
TIMEOUT_REFUSES = ("soon",)


class Service:
    """A service manager with the members the entrypoint render reads."""

    def __init__(self, timeout, pre_run_cmds=None):
        self.service_name = "server"
        self.implementation_name = "picoquic"
        self.environments = {}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [
                ShellCommand("echo 'pre-run'", is_critical=True),
                *(pre_run_cmds or []),
            ],
            "post_run_cmds": [],
            "run_cmd": {
                "working_dir": "/app",
                "command_binary": "picoquicdemo",
                "command_args": "-p 4443",
                "timeout": timeout,
                "command_env": {},
            },
        }

    def is_tester(self):
        return False


def render_entrypoint(tmp_path, timeout, pre_run_cmds=None):
    """Render the service's entrypoint the way the compose environment does."""
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    service = Service(timeout, pre_run_cmds)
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
    return script


def command_step(script_text):
    """Cut the rendered lines that apply the wrapper and the run timeout.

    The step starts with the rendered service command (its ``FULL_CMD=``
    assignment) and runs up to the output redirection, so the hostname
    resolution and the rest of the entrypoint stay out of it.
    """
    lines = script_text.splitlines()
    full_cmd = next(line for line in lines if re.match(r'FULL_CMD="[^$]', line))
    start = next(i for i, line in enumerate(lines) if line.startswith(STEP_START))
    end = next(i for i, line in enumerate(lines) if line.strip() == STEP_END)
    return "\n".join([full_cmd, *lines[start:end]])


def write_stand_ins(bin_dir, stand_ins):
    """Write each stand-in as an executable bash script in bin_dir."""
    bin_dir.mkdir(parents=True)
    for name, body in stand_ins.items():
        stand_in = bin_dir / name
        stand_in.write_text("#!/bin/bash\n" + body)
        stand_in.chmod(0o755)


def run_step(tmp_path, step, wrapper, has_timeout=True):
    """Run the command step and the command it builds, with stand-in binaries.

    Args:
        tmp_path: A directory for the stand-ins, the wrapper file and the logs.
        step: The rendered lines from ``command_step``.
        wrapper: The wrapper file's text, or None for a service without one.
        has_timeout: False for a run that finds no timeout: its PATH holds only
            the other stand-ins and the commands the step itself runs.

    Returns:
        The bash result, the stand-ins' calls in order, and the wrapping log's
        lines.
    """
    bin_dir = tmp_path / "bin"
    write_stand_ins(bin_dir, STAND_INS)
    path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    if not has_timeout:
        (bin_dir / "timeout").unlink()
        for command in ("awk", "bash", "cat"):
            (bin_dir / command).symlink_to(shutil.which(command))
        path = str(bin_dir)
    logs = tmp_path / "logs"
    logs.mkdir()
    if wrapper is not None:
        (logs / "server_exec_env_wrappers.txt").write_text(wrapper)
    calls = tmp_path / "calls.txt"
    script = tmp_path / "step.sh"
    script.write_text(
        'log() { echo "$*"; }\n'
        + step.replace("/app/logs/", f"{logs}/")
        # The step stops inside the "is there a command" branch: close it.
        + "\nfi\n"
        + 'bash -c "$WRAPPED_CMD"\n'
    )
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": path,
            "CALLS": str(calls),
        },
        check=False,
    )
    wrapping_log = logs / "server_exec_env_wrapping.log"
    return (
        result,
        calls.read_text().splitlines() if calls.exists() else [],
        wrapping_log.read_text().splitlines() if wrapping_log.exists() else [],
    )


@pytest.mark.parametrize(
    "timeout",
    [60, None, "0x10", "1m", "0s", "inf", "soon", '5"', "5`", "5$("],
    ids=[
        "timeout",
        "no-timeout",
        "hex",
        "suffix",
        "zero",
        "inf",
        "refused",
        "lone-quote",
        "lone-backquote",
        "open-substitution",
    ],
)
def test_the_rendered_entrypoint_is_valid_bash(tmp_path, timeout):
    """The entrypoint rendered with each run timeout spelling parses as bash.

    A syntax guard: the plain spellings also parse where the entrypoint read
    the run timeout in the template itself, and the verdict tests below prove
    their reading. An odd quote, backquote or parenthesis in any line that
    names the value, also one that never runs, can break the whole script.
    """
    script = render_entrypoint(tmp_path, timeout)

    syntax = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert syntax.returncode == 0, syntax.stderr


def test_the_wrapper_receives_the_bare_command_and_the_timeout_wraps_it(tmp_path):
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, wrapping_log = run_step(
        tmp_path / "run", step, 'fakewrap --opt "$@"'
    )

    assert result.returncode == 0, result.stderr
    assert calls == [
        f"timeout 60 fakewrap --opt {SERVICE_COMMAND}",
        f"fakewrap --opt {SERVICE_COMMAND}",
        SERVICE_COMMAND,
    ]
    assert "Setting timeout for main command: 60 seconds" in result.stdout
    assert f"Main command: {SERVICE_COMMAND}" in result.stdout
    assert (
        f"Running command: timeout 60 fakewrap --opt {SERVICE_COMMAND}" in result.stdout
    )
    assert wrapping_log == [
        'Execution environment wrappers applied: fakewrap --opt "$@"',
        f"Main command: {SERVICE_COMMAND}",
        f"Wrapped command after substitution: fakewrap --opt {SERVICE_COMMAND}",
        "Wrapped command under the run timeout: "
        f"timeout 60 fakewrap --opt {SERVICE_COMMAND}",
    ]


@pytest.mark.parametrize(
    "timeout, named",
    [("1m", "1m (60 s)"), ("0x10", "0x10 (16 s)"), ("0s", "0s (0 s)")],
    ids=["suffix", "hex", "zero"],
)
def test_the_timeout_line_names_a_value_not_in_seconds_with_its_seconds(
    tmp_path, timeout, named
):
    step = command_step(render_entrypoint(tmp_path, timeout).read_text())

    result, calls, _ = run_step(tmp_path / "run", step, None)

    assert result.returncode == 0, result.stderr
    assert calls[0] == f"timeout {timeout} {SERVICE_COMMAND}"
    assert f"Setting timeout for main command: {named}" in result.stdout.splitlines()


def test_without_a_wrapper_the_timeout_runs_the_service(tmp_path):
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, wrapping_log = run_step(tmp_path / "run", step, None)

    assert result.returncode == 0, result.stderr
    assert calls == [f"timeout 60 {SERVICE_COMMAND}", SERVICE_COMMAND]
    assert f"Running command: timeout 60 {SERVICE_COMMAND}" in result.stdout
    assert wrapping_log == []


@pytest.mark.parametrize(
    "wrapper, missing",
    [
        ('missingwrap --opt "$@"', "missingwrap"),
        ('timeout 300 missingwrap --opt "$@"', "missingwrap"),
        ('-v --opt "$@"', "-v"),
        ('-- "$@"', "--"),
        ('timeout 300 -v --opt "$@"', "-v"),
        ('timeout 300 -- "$@"', "--"),
        # No program can be written with a parenthesis alone: bash refuses it.
        ('timeout 300 (fakewrap --opt "$@"', "(fakewrap"),
        ('timeout 300 fakewrap) --opt "$@"', "fakewrap)"),
    ],
    ids=[
        "plain",
        "behind-a-limit",
        "option-word",
        "end-of-options-word",
        "option-word-behind-a-limit",
        "end-of-options-word-behind-a-limit",
        "open-parenthesis-behind-a-limit",
        "close-parenthesis-behind-a-limit",
    ],
)
def test_a_wrapper_whose_binary_is_missing_runs_the_service_under_the_timeout(
    tmp_path, wrapper, missing
):
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, wrapping_log = run_step(tmp_path / "run", step, wrapper)

    assert result.returncode == 0, result.stderr
    assert (
        f"WARNING: Wrapper binary '{missing}' not found. "
        "Falling back to direct execution."
    ) in result.stdout.splitlines()
    assert calls == [f"timeout 60 {SERVICE_COMMAND}", SERVICE_COMMAND]
    assert wrapping_log == []


# The program of a wrapper and its option, BIN standing for the program's folder
# and HOME: a plain word, or one the shell quotes, expands, redirects or splits
# into two commands.
PRESENT_PROGRAMS = (
    "fakewrap --opt",
    "BIN/fakewrap --opt",
    "'BIN/fakewrap' --opt",
    '"BIN/fakewrap" --opt',
    "BIN/fake\\wrap --opt",
    "~/fakewrap --opt",
    "$HOME/fakewrap --opt",
    "`echo BIN/fakewrap` --opt",
    "BIN/fakewra[p] --opt",
    "BIN/fakewr* --opt",
    "BIN/fakewra? --opt",
    "{BIN/fakewrap,--opt}",
    "BIN/fakewrap>/dev/null --opt",
    "BIN/fakewrap</dev/null --opt",
    "true;BIN/fakewrap --opt",
    "true&&BIN/fakewrap --opt",
    "false||BIN/fakewrap --opt",
)


@pytest.mark.parametrize("program", PRESENT_PROGRAMS)
def test_a_present_program_behind_a_time_limit_wraps_the_service(
    tmp_path, monkeypatch, program
):
    """The check looks up a plain word only, so one the shell changes still runs."""
    bin_dir = tmp_path / "run" / "bin"
    monkeypatch.setenv("HOME", str(bin_dir))
    program = program.replace("BIN", str(bin_dir))
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, _ = run_step(tmp_path / "run", step, f'timeout 300 {program} "$@"')

    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stdout
    assert [call.split(" ", 2)[:2] for call in calls[:2]] == [
        ["timeout", "60"],
        ["timeout", "300"],
    ]
    assert calls[2:] == [f"fakewrap --opt {SERVICE_COMMAND}", SERVICE_COMMAND]


@pytest.mark.parametrize(
    "limited, limit",
    [
        ("2>/dev/null 300 fakewrap", "300"),
        ("300;fakewrap", "300"),
        ("300||fakewrap", "300"),
        ("3$(( 0 )) fakewrap", "30"),
        ("5$(echo m) fakewrap", "5m"),
    ],
)
def test_a_present_program_behind_a_limit_the_shell_changes_wraps_the_service(
    tmp_path, limited, limit
):
    """The word behind such a limit is not the program, so it is not looked up.

    A control: the rows also pass where the check never looks behind a limit.
    """
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, _ = run_step(tmp_path / "run", step, f'timeout {limited} --opt "$@"')

    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stdout
    assert [call.split(" ", 2)[:2] for call in calls[:2]] == [
        ["timeout", "60"],
        ["timeout", limit],
    ]
    assert calls[2:] == [f"fakewrap --opt {SERVICE_COMMAND}", SERVICE_COMMAND]


def test_the_program_behind_a_time_limit_is_found_whatever_ifs_holds(tmp_path):
    """The service may set IFS, which ``read`` splits by: the check leaves it set."""
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, _ = run_step(
        tmp_path / "run",
        f'IFS=:\n{step}\necho "IFS=$IFS"',
        'timeout 300 missingwrap --opt "$@"',
    )

    assert result.returncode == 0, result.stderr
    assert (
        "WARNING: Wrapper binary 'missingwrap' not found. "
        "Falling back to direct execution."
    ) in result.stdout.splitlines()
    assert "IFS=:" in result.stdout.splitlines()
    assert calls == [f"timeout 60 {SERVICE_COMMAND}", SERVICE_COMMAND]


def test_a_time_limit_with_no_word_behind_it_is_applied_as_written(tmp_path):
    """Such a wrapper names no program, so none is looked up or called missing."""
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, _ = run_step(tmp_path / "run", step, "timeout 300")

    assert "WARNING" not in result.stdout
    assert calls == ["timeout 60 timeout 300", "timeout 300"]


def test_a_missing_timeout_is_named_and_not_the_program_behind_it(tmp_path):
    step = command_step(render_entrypoint(tmp_path, None).read_text())

    result, calls, _ = run_step(
        tmp_path / "run", step, 'timeout 300 fakewrap --opt "$@"', has_timeout=False
    )

    assert result.returncode == 0, result.stderr
    assert (
        "WARNING: Wrapper binary 'timeout' not found. "
        "Falling back to direct execution."
    ) in result.stdout.splitlines()
    assert calls == [SERVICE_COMMAND]


def test_a_wrapper_that_is_only_a_time_limit_is_applied(tmp_path):
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, _ = run_step(tmp_path / "run", step, 'timeout 300 "$@"')

    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stdout
    assert calls == [
        f"timeout 60 timeout 300 {SERVICE_COMMAND}",
        f"timeout 300 {SERVICE_COMMAND}",
        SERVICE_COMMAND,
    ]


def test_a_time_limit_behind_an_option_is_applied_as_written(tmp_path):
    """The check looks up a program behind ``timeout N`` only, not behind options."""
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, _ = run_step(
        tmp_path / "run", step, 'timeout -v 300 fakewrap --opt "$@"'
    )

    assert "WARNING" not in result.stdout
    # The stand-in timeout reads one word before the command, so the run ends here.
    assert calls == [
        f"timeout 60 timeout -v 300 fakewrap --opt {SERVICE_COMMAND}",
        f"timeout -v 300 fakewrap --opt {SERVICE_COMMAND}",
    ]


@pytest.mark.parametrize("limit", ["", "timeout 30 "], ids=["plain", "behind-a-limit"])
def test_a_wrapper_of_two_lines_is_left_out(tmp_path, limit):
    """Its second line would run the service outside the run timeout."""
    step = command_step(render_entrypoint(tmp_path, 60).read_text())

    result, calls, wrapping_log = run_step(
        tmp_path / "run", step, f'{limit}fakewrap --opt\n"$@"'
    )

    assert result.returncode == 0, result.stderr
    assert "WARNING: Wrapper binary '" in result.stdout
    assert calls == [f"timeout 60 {SERVICE_COMMAND}", SERVICE_COMMAND]
    assert wrapping_log == []


# Run timeouts that hold shell text: MARK is a file each would create if the
# shell ran it.
SHELL_TEXTS = (
    '5"; touch MARK; echo "',
    "$(touch MARK)",
    "`touch MARK`",
    "'; touch MARK; '",
    "5; touch MARK",
    "\\$HOME \\",
)


@pytest.mark.parametrize("timeout", SHELL_TEXTS)
def test_timeout_receives_the_run_timeout_as_written(tmp_path, timeout):
    """No part of the value runs, and the log lines hold it as written."""
    mark = tmp_path / "mark"
    timeout = timeout.replace("MARK", str(mark))
    step = command_step(render_entrypoint(tmp_path, timeout).read_text())

    result, calls, _ = run_step(tmp_path / "run", step, None)

    assert not mark.exists()
    assert result.returncode == 0, result.stderr
    assert calls == [f"timeout {timeout} {SERVICE_COMMAND}", SERVICE_COMMAND]
    log = result.stdout.splitlines()
    assert f"Setting timeout for main command: {timeout} seconds" in log
    assert f"Running command: timeout {shlex.quote(timeout)} {SERVICE_COMMAND}" in log


def test_without_a_timeout_nothing_is_added(tmp_path):
    text = render_entrypoint(tmp_path, None).read_text()
    step = command_step(text)

    result, calls, wrapping_log = run_step(
        tmp_path / "run", step, 'fakewrap --opt "$@"'
    )

    assert 'WRAPPED_CMD="timeout' not in step
    assert result.returncode == 0, result.stderr
    assert calls == [f"fakewrap --opt {SERVICE_COMMAND}", SERVICE_COMMAND]
    assert "Setting timeout for main command" not in result.stdout
    assert wrapping_log[-1] == (
        f"Wrapped command after substitution: fakewrap --opt {SERVICE_COMMAND}"
    )


def wrapper_file_removals(script_text):
    """Return the rendered lines that remove the service's wrapper file."""
    return [
        line.strip()
        for line in script_text.splitlines()
        if line.strip().startswith("rm -f") and WRAPPER_FILE in line
    ]


def wrapper_write_commands(wrapper):
    """Return the pre-run commands a strace environment writes ``wrapper`` with."""
    pre_run = []
    service = SimpleNamespace(
        service_name="server", role=ProtocolRole.SERVER, environments={}, run_cmd={}
    )
    builder = create_execution_environment_builder(
        service, "strace", "ts1", lambda *args, **kwargs: None
    )
    builder.add_wrapper_command(wrapper)
    builder.build_and_apply(
        lambda target, kind, commands: pre_run.extend(commands["pre_run_cmds"])
    )
    return pre_run


def strace_wrapper_write():
    """Return the pre-run block a strace wrapper writes the wrapper file with."""
    [block] = [
        block.group(0)
        for command in wrapper_write_commands("/usr/bin/strace -f")
        for block in WRAPPER_WRITE_BLOCK.finditer(command)
    ]
    return block


def test_a_wrapper_left_in_a_reused_log_directory_is_removed_before_pre_run(
    tmp_path,
):
    text = render_entrypoint(tmp_path, 60).read_text()
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "server_exec_env_wrappers.txt").write_text('fakegdb --batch "$@"\n')
    script = "\n".join([*wrapper_file_removals(text), strace_wrapper_write()])

    subprocess.run(
        ["bash", "-c", script.replace("/app/logs", str(logs))],
        check=True,
        capture_output=True,
    )

    # The run's first wrapper write finds no wrapper to replace.
    setup_log = (logs / "server_exec_env_setup.log").read_text()
    assert "WARNING" not in setup_log
    wrapper = (logs / "server_exec_env_wrappers.txt").read_text()
    assert wrapper == '/usr/bin/strace -f "$@"\n'
    # The removal runs before the pre-run phase, where every wrapper write runs.
    lines = [line.strip() for line in text.splitlines()]
    [removal] = wrapper_file_removals(text)
    assert lines.index(removal) < lines.index('PHASE_DIR="/app/logs/pre-run"')


def setup_and_command_step(script_text, app):
    """Cut the rendered build phases through the wrapper file's check, then the step.

    The first part runs in the entrypoint's order: the build phases, the ready
    signal, the pre-run phase and the wrapper file's check, wherever the removal
    of an earlier run's wrapper file sits among them. A stand-in for the
    entrypoint's command runner evaluates each phase command in the shell.
    """
    lines = script_text.splitlines()
    setup = lines[lines.index(SETUP_START) : lines.index(SETUP_END)]
    return "\n".join(
        [
            'execute_with_error_tracking() { eval "$2"; }',
            *setup,
            command_step(script_text),
        ]
    ).replace("/app/coordination", f"{app}/coordination")


@pytest.mark.parametrize(
    "pre_run_wrapper, wrapped",
    [(None, []), ("fakewrap --opt", ["fakewrap --opt"])],
    ids=["no-wrapper", "pre-run-wrapper"],
)
def test_a_wrapper_left_in_a_reused_log_directory_wraps_no_later_run(
    tmp_path, pre_run_wrapper, wrapped
):
    pre_run = wrapper_write_commands(pre_run_wrapper) if pre_run_wrapper else []
    text = render_entrypoint(tmp_path, 60, pre_run).read_text()
    step = setup_and_command_step(text, tmp_path / "app")

    result, calls, wrapping_log = run_step(
        tmp_path / "run", step, 'timeout 300 fakewrap --opt "$@"'
    )

    # The run applies only the wrapper its own pre-run phase writes, if any.
    assert result.returncode == 0, result.stderr
    command = " ".join([*wrapped, SERVICE_COMMAND])
    assert f"Running command: timeout 60 {command}" in result.stdout
    assert calls == [
        f"timeout 60 {command}",
        *[f"{wrapper} {SERVICE_COMMAND}" for wrapper in wrapped],
        SERVICE_COMMAND,
    ]
    assert bool(wrapping_log) == bool(wrapped)
    setup_log = tmp_path / "run" / "logs" / "server_exec_env_setup.log"
    if wrapped:
        assert "WARNING" not in setup_log.read_text()


def gnu_timeout():
    """Return the path of GNU timeout; skip the test where the machine has none."""
    timeout = shutil.which("timeout")
    version = (
        subprocess.run(
            [timeout, "--version"], capture_output=True, text=True, check=False
        ).stdout
        if timeout
        else ""
    )
    if "GNU coreutils" not in version:
        pytest.skip("this machine has no GNU coreutils timeout on PATH")
    return timeout


def run_on_the_clock(
    tmp_path,
    timeout,
    runs_for,
    ends_with,
    date_n=None,
    server=False,
    real_timeout=None,
):
    """Run the rendered lines from the command step through the status check.

    The run uses the stand-in clock: the service moves it on by ``runs_for``
    seconds and exits with ``ends_with``. ``date_n`` makes date act as one
    without %N (see CLOCK_STAND_INS).

    With ``server`` set, the run has ROLE=server, so the readiness wait runs
    between the start and the wait for the command, with the rendered socket
    check, no socket table and its own coordination directory: no port ever
    opens. The service then waits until the clock has moved ``runs_for``
    seconds from the run's start and exits, and the wait's pauses move the
    clock (see SERVER_CLOCK_STAND_INS).

    ``real_timeout`` names a timeout to run in place of the stand-in one.

    Returns:
        The bash result; its stdout ends with the line ``RUN_STATUS=<status>``.
    """
    lines = render_entrypoint(tmp_path, timeout).read_text().splitlines()
    full_cmd = next(line for line in lines if re.match(r'FULL_CMD="[^$]', line))
    start = next(i for i, line in enumerate(lines) if line.startswith(STEP_START))
    end = lines.index("fi", lines.index(STATUS_START))
    run = tmp_path / "run"
    stand_ins = dict(SERVER_CLOCK_STAND_INS if server else CLOCK_STAND_INS)
    if real_timeout is not None:
        stand_ins["timeout"] = f'exec {shlex.quote(real_timeout)} "$@"\n'
    write_stand_ins(run / "bin", stand_ins)
    logs = run / "logs"
    logs.mkdir()
    clock = run / "clock"
    clock.write_text(f"{CLOCK_START}\n")
    functions = []
    if server:
        check_start = lines.index(PORT_CHECK_START)
        functions = lines[check_start : lines.index("}", check_start) + 1]
        (run / "proc_net").mkdir()
        (run / "coordination").mkdir()
    script = run / "run.sh"
    script.write_text(
        "\n".join(
            [
                'log() { echo "$*"; }',
                *functions,
                f'RUNTIME_DIR="{run}/runtime"',
                'mkdir -p "$RUNTIME_DIR"',
                full_cmd,
                *lines[start : end + 1],
                'echo "RUN_STATUS=$RUN_STATUS"',
            ]
        )
        .replace("/app/logs/", f"{logs}/")
        .replace("/proc/net/", f"{run}/proc_net/")
        .replace("/app/coordination/", f"{run}/coordination/")
    )
    env = {
        key: value for key, value in os.environ.items() if key not in ("ROLE", "PORT")
    }
    if server:
        env["ROLE"] = "server"
    env.update(
        PATH=f"{run / 'bin'}{os.pathsep}{os.environ['PATH']}",
        CLOCK=str(clock),
        RUNS_FOR_NS=str(round(runs_for * 1_000_000_000)),
        ENDS_WITH=str(ends_with),
        TIMEOUT_REFUSES=" ".join(TIMEOUT_REFUSES),
    )
    if date_n is not None:
        env["DATE_N"] = date_n
    return subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def verdict(result):
    """Return the status check's warning lines."""
    return [line for line in result.stdout.splitlines() if "WARNING: Command" in line]


@pytest.mark.parametrize(
    "status, timeout", [(137, 60), (124, 600)], ids=["sigkill", "inner-timeout"]
)
def test_a_status_before_the_run_timeout_is_not_called_a_timeout(
    tmp_path, status, timeout
):
    result = run_on_the_clock(tmp_path, timeout, runs_for=1, ends_with=status)

    assert result.stderr == ""
    assert f"RUN_STATUS={status}" in result.stdout
    assert verdict(result) == [
        f"WARNING: Command ended with status {status} after 1 s, before the run "
        f"timeout ({timeout} s): an inner timeout or a SIGKILL"
    ]


@pytest.mark.parametrize("status", [124, 137])
def test_a_status_at_the_run_timeout_is_called_a_timeout(tmp_path, status):
    result = run_on_the_clock(tmp_path, 60, runs_for=60, ends_with=status)

    assert result.stderr == ""
    assert verdict(result) == ["WARNING: Command timed out after 60 seconds"]


def test_without_a_run_timeout_a_status_is_not_called_a_timeout(tmp_path):
    result = run_on_the_clock(tmp_path, None, runs_for=600, ends_with=124)

    assert result.stderr == ""
    assert verdict(result) == [
        "WARNING: Command ended with status 124 (no run timeout set): an inner "
        "timeout or a SIGKILL"
    ]


@pytest.mark.parametrize(
    "runs_for, expected",
    [
        (
            59.5,
            "WARNING: Command ended with status 124 after 59 s, before the run "
            "timeout (60 s): an inner timeout or a SIGKILL",
        ),
        (60, "WARNING: Command timed out after 60 seconds"),
    ],
    ids=["half-a-second-before", "at-the-run-timeout"],
)
def test_the_run_time_is_read_below_the_second(tmp_path, runs_for, expected):
    # The clock starts nine tenths into a second: whole seconds would read
    # 59.5 s as 60.
    result = run_on_the_clock(tmp_path, 60, runs_for=runs_for, ends_with=124)

    assert result.stderr == ""
    assert verdict(result) == [expected]


@pytest.mark.parametrize("date_n", ["literal", "dropped"])
@pytest.mark.parametrize(
    "runs_for, expected",
    [
        (
            1,
            "WARNING: Command ended with status 124 after 1 s, before the run "
            "timeout (60 s): an inner timeout or a SIGKILL",
        ),
        (60, "WARNING: Command timed out after 60 seconds"),
    ],
    ids=["before", "at-the-run-timeout"],
)
def test_a_date_without_nanoseconds_reads_whole_seconds(
    tmp_path, date_n, runs_for, expected
):
    result = run_on_the_clock(
        tmp_path, 60, runs_for=runs_for, ends_with=124, date_n=date_n
    )

    assert result.stderr == ""
    assert verdict(result) == [expected]


def before(runs_for, timeout_text):
    """Return the verdict on a 124 after ``runs_for`` s, before the run timeout."""
    return (
        f"WARNING: Command ended with status 124 after {runs_for} s, before the "
        f"run timeout ({timeout_text}): an inner timeout or a SIGKILL"
    )


def unset(timeout_text):
    """Return the verdict on a 124 under a run timeout that sets no time limit."""
    return (
        f"WARNING: Command ended with status 124 (run timeout {timeout_text} sets "
        "none): an inner timeout or a SIGKILL"
    )


@pytest.mark.parametrize(
    "timeout, runs_for, status, expected",
    [
        (2.5, 2.5, 124, ["WARNING: Command timed out after 2.5 seconds"]),
        (2.5, 2, 124, [before(2, "2.5 s")]),
        ("1m", 60, 124, ["WARNING: Command timed out after 1m (60 s)"]),
        ("1m", 30, 124, [before(30, "1m = 60 s")]),
        # The real timeout refuses the value: it never runs the command.
        ("soon", 5, 125, []),
    ],
    ids=["float-at", "float-before", "suffix-at", "suffix-before", "unreadable"],
)
def test_a_float_or_suffixed_run_timeout_is_compared_in_milliseconds(
    tmp_path, timeout, runs_for, status, expected
):
    result = run_on_the_clock(tmp_path, timeout, runs_for=runs_for, ends_with=124)

    assert result.stderr == ""
    assert f"RUN_STATUS={status}" in result.stdout
    assert verdict(result) == expected


SPELLINGS = [
    ("0x10", 16, ["WARNING: Command timed out after 0x10 (16 s)"]),
    ("0x0.8", 0.5, ["WARNING: Command timed out after 0x0.8 (0.5 s)"]),
    ("0x1d", 29, ["WARNING: Command timed out after 0x1d (29 s)"]),
    ("0s", 1, [unset("0s")]),
    ("0.0", 1, [unset("0.0")]),
    ("0", 1, [unset("0")]),
    ("30s", 30, ["WARNING: Command timed out after 30s (30 s)"]),
    ("30s", 29, [before(29, "30s = 30 s")]),
    ("1h", 3600, ["WARNING: Command timed out after 1h (3600 s)"]),
    ("1h", 3599.5, [before(3599, "1h = 3600 s")]),
    ("1d", 86400, ["WARNING: Command timed out after 1d (86400 s)"]),
    (" 60 ", 60, ["WARNING: Command timed out after 60 seconds"]),
    ("1e9", 1, [before(1, "1e9 s")]),
    ("inf", 1, [before(1, "inf s")]),
]


@pytest.mark.parametrize(
    "timeout, runs_for, expected",
    SPELLINGS,
    ids=[
        "hex-at",
        "hex-fraction-at",
        "hex-ending-in-d-at",
        "zero-seconds",
        "zero-point-zero",
        "zero-text",
        "seconds-suffix-at",
        "seconds-suffix-before",
        "hours-at",
        "hours-half-a-second-before",
        "days-at",
        "blanks-around-at",
        "armed-far",
        "never",
    ],
)
def test_every_spelling_timeout_reads_gets_its_verdict(
    tmp_path, timeout, runs_for, expected
):
    result = run_on_the_clock(tmp_path, timeout, runs_for=runs_for, ends_with=124)

    assert result.stderr == ""
    assert "RUN_STATUS=124" in result.stdout
    assert verdict(result) == expected


@pytest.mark.parametrize("timeout", SHELL_TEXTS)
def test_the_status_check_logs_the_run_timeout_as_written(tmp_path, timeout):
    """The verdict line holds the value and runs no part of it.

    The stand-in timeout accepts the value, which the real one refuses.
    """
    mark = tmp_path / "mark"
    timeout = timeout.replace("MARK", str(mark))

    result = run_on_the_clock(tmp_path, timeout, runs_for=5, ends_with=124)

    assert not mark.exists()
    assert result.stderr == ""
    assert verdict(result) == [before(5, f"{timeout} s")]


@pytest.mark.parametrize(
    "timeout, runs_for, setting, expected",
    [
        (
            "\n60",
            60,
            " 60 seconds",
            ["WARNING: Command timed out after  60 seconds"],
        ),
        ("\n60", 5, " 60 seconds", [before(5, " 60 s")]),
        ("\n-0", 5, " -0 seconds", [unset(" -0")]),
    ],
    ids=["at", "before", "no-limit"],
)
def test_a_newline_in_the_run_timeout_is_a_space_in_the_log(
    tmp_path, timeout, runs_for, setting, expected
):
    result = run_on_the_clock(tmp_path, timeout, runs_for=runs_for, ends_with=124)

    assert result.stderr == ""
    log = result.stdout.splitlines()
    assert f"Setting timeout for main command: {setting}" in log
    assert verdict(result) == expected


@pytest.mark.parametrize("timeout", ["60\n", "-k 5 1"], ids=["newline", "options"])
def test_the_real_timeout_refuses_the_value_and_starts_no_service(tmp_path, timeout):
    """GNU timeout reads the value whole and exits 125, so nothing runs unlimited."""
    result = run_on_the_clock(
        tmp_path, timeout, runs_for=5, ends_with=124, real_timeout=gnu_timeout()
    )

    assert "RUN_STATUS=125" in result.stdout
    # The service moves the clock on when it runs.
    assert (tmp_path / "run" / "clock").read_text() == f"{CLOCK_START}\n"
    assert verdict(result) == []


@pytest.mark.parametrize("status", [124, 137])
def test_a_servers_early_status_is_not_called_the_run_timeout(tmp_path, status):
    # The server exits at once and its port never opens, so the readiness wait
    # runs on for 60 s of clock, past the 30 s run timeout. The run time ends
    # where the wait saw the server end, a pass or so in: each pass moves the
    # clock half a second, so the seconds it reads vary with the machine's load.
    result = run_on_the_clock(tmp_path, 30, runs_for=0, ends_with=status, server=True)

    assert result.stderr == ""
    assert f"RUN_STATUS={status}" in result.stdout
    [line] = verdict(result)
    assert line.startswith(f"WARNING: Command ended with status {status} after ")
    assert line.endswith("before the run timeout (30 s): an inner timeout or a SIGKILL")


def test_a_servers_run_timeout_shorter_than_the_readiness_wait_is_called_a_timeout(
    tmp_path,
):
    # The server ends once 30 s of clock have passed, within the readiness wait.
    result = run_on_the_clock(tmp_path, 30, runs_for=30, ends_with=124, server=True)

    assert result.stderr == ""
    assert "RUN_STATUS=124" in result.stdout
    assert verdict(result) == ["WARNING: Command timed out after 30 seconds"]


def _alive(pid):
    """Return whether pid names a process that is neither gone nor a zombie.

    A zombie still answers a signal 0, and one whose parent is a PID 1 that
    does not reap stays one, so the process state is read too: from /proc, or
    from ps where there is no /proc. A process whose state cannot be read
    counts as alive.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    if Path("/proc/self/stat").exists():
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            return False
        state = stat.rpartition(")")[2].strip()
    else:
        try:
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
        except OSError:
            state = ""
    return not state.startswith("Z")


def _running(pids):
    """Return the pids that still name a live process."""
    return [pid for pid in pids if _alive(pid)]


def test_the_real_run_timeout_ends_the_service_the_wrapper_started(tmp_path):
    """GNU timeout signals the wrapped command's whole process group.

    The wrapper runs the service as its child, not by exec, so the service dies
    at the run timeout only if timeout signals the group. The rendered lines run
    from the service command through the status check, with setsid stood in by
    an exec and a service that sleeps far past the 2 s run timeout.
    """
    gnu_timeout()
    lines = render_entrypoint(tmp_path, 2).read_text().splitlines()
    full_cmd = next(line for line in lines if re.match(r'FULL_CMD="[^$]', line))
    start = next(i for i, line in enumerate(lines) if line.startswith(STEP_START))
    end = lines.index("fi", lines.index(STATUS_START))
    run = tmp_path / "run"
    bin_dir = run / "bin"
    write_stand_ins(
        bin_dir,
        {
            "setsid": 'exec "$@"\n',
            "holdwrap": '"$@"\n',
            "picoquicdemo": 'echo $$ >> "$PIDS"\nexec sleep 30\n',
        },
    )
    logs = run / "logs"
    logs.mkdir()
    (logs / "server_exec_env_wrappers.txt").write_text('holdwrap "$@"\n')
    pids = run / "pids.txt"
    script = run / "run.sh"
    script.write_text(
        "\n".join(
            [
                'log() { echo "$*"; }',
                f'RUNTIME_DIR="{run}/runtime"',
                'mkdir -p "$RUNTIME_DIR"',
                full_cmd,
                *lines[start : end + 1],
                'echo "RUN_STATUS=$RUN_STATUS"',
            ]
        ).replace("/app/logs/", f"{logs}/")
    )
    env = {key: value for key, value in os.environ.items() if key != "ROLE"}
    env.update(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", PIDS=str(pids))
    service_pids = []
    try:
        result = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        service_pids = [int(pid) for pid in pids.read_text().split()]
        # A signalled service is gone at once; one that outlives the run sleeps on.
        deadline = time.monotonic() + 1
        while _running(service_pids) and time.monotonic() < deadline:
            time.sleep(0.1)

        assert "RUN_STATUS=124" in result.stdout, result.stdout + result.stderr
        assert "WARNING: Command timed out after 2 seconds" in result.stdout
        assert service_pids
        assert _running(service_pids) == []
    finally:
        # The pid file also names a service left running when the run itself
        # outlived its own limit.
        if pids.exists():
            service_pids = [int(pid) for pid in pids.read_text().split()]
        for pid in _running(service_pids):
            # A service that exits between the check and the kill is gone.
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

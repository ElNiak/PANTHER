"""Strace's availability step reads the binary that strace_binary names.

The step runs before the traced service starts. When that binary is missing,
its setup log names it, lists that one path and names the strace on PATH, and
the step still ends with status 0; a binary that is present is found and asked
for its version, also when its path holds a space, '$' or a quote. The
environment is set up through setup_environment with the real command builder,
and the generated step is run with bash, with the container's logs folder moved
into the test's folder.
"""

import os
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

SERVICE = "server"
SETUP_LOG = f"{SERVICE}_strace_exec_env_setup.log"
SETUP_ERR_LOG = f"{SETUP_LOG}.err"


def _run_availability_step(tmp_path, strace_binary):
    """Set strace up with strace_binary, run its availability step with bash.

    Returns:
        The step's exit status, its setup log's text and the names of the
        files the step left in the logs folder.
    """
    env = StraceEnvironment(
        StraceConfig(strace_binary=strace_binary),
        str(tmp_path / "out"),
        "execution_environment",
        "strace",
        EventManager(),
    )
    service = SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="ts1",
        plugin_manager=MagicMock(),
    )
    (step,) = [
        command
        for command in service.run_cmd["pre_run_cmds"]
        if "command -v" in command
    ]
    logs = tmp_path / "logs"
    logs.mkdir()
    # The entrypoint evals a multi-line step and then handles its status, so
    # the step is eval'd the same way. The step's log paths are bare words, so
    # the test's folder goes in quoted: pytest's folder may hold a space. The C
    # locale keeps ls's messages in English. The step runs in a folder of its
    # own, so a relative path such as '-x' names nothing pytest's folder holds.
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'eval "$1"; echo "step status $?"',
            "bash",
            step.replace("/app/logs", shlex.quote(str(logs))),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "LC_ALL": "C"},
        cwd=workdir,
    )
    (status_line,) = [
        line for line in result.stdout.splitlines() if line.startswith("step status ")
    ]
    return (
        int(status_line.split()[-1]),
        (logs / SETUP_LOG).read_text(),
        sorted(path.name for path in logs.iterdir()),
    )


@pytest.mark.parametrize(
    "strace_binary",
    [
        "/nonexistent/strace",
        "/no such/strace",
        "/no  such/strace",
        "$HOME/strace",
        "-x",
        "-v",
        "--",
    ],
)
def test_a_missing_strace_binary_is_named_in_the_setup_log(tmp_path, strace_binary):
    # Two spaces stay two only if the echoed messages are quoted, and '$HOME'
    # stays as written only if nothing in the step expands it. A value that
    # starts with '-' is looked up and listed as a name, never read as an
    # option: read as `command`'s own option, '-v' or '--' leaves it no name to
    # look up, and it reports the binary as found
    status, log, files = _run_availability_step(tmp_path, strace_binary)

    # A missing strace does not fail the step, so the pre-run phase goes on
    assert status == 0
    assert f"ERROR: strace not found at {strace_binary}" in log
    assert "strace found at" not in log
    # ls's own refusal reaches the log, then the step's line, then the strace
    # on PATH (not strace's default path), then the strace package (whatever
    # the host's dpkg says, or its fallback)
    lines = log.splitlines()
    (refusal,) = [
        i for i, line in enumerate(lines) if "No such file or directory" in line
    ]
    (no_file,) = [
        i for i, line in enumerate(lines) if line == f"No file at {strace_binary}"
    ]
    (path_line,) = [
        i for i, line in enumerate(lines) if line.startswith("strace on PATH: ")
    ]
    assert refusal < no_file < path_line < len(lines) - 1
    assert files == [SETUP_LOG, SETUP_ERR_LOG]


def test_a_folder_named_as_the_binary_is_listed_as_itself(tmp_path):
    folder = tmp_path / "binary"
    folder.mkdir()
    (folder / "inner-file").write_text("")

    _, log, _ = _run_availability_step(tmp_path, str(folder))

    assert f"ERROR: strace not found at {folder}" in log
    # ls's own line for the folder: its mode starts with 'd', its name ends it
    assert any(
        line.startswith("d") and line.endswith(str(folder)) for line in log.splitlines()
    ), log
    assert "inner-file" not in log
    # The folder exists, so the step's no-file line is not written
    assert "No file at" not in log


def test_a_path_holding_a_space_is_listed_as_one_path(tmp_path):
    # The path's first word is a folder that exists: listed apart, it would
    # show up in the log
    folder = tmp_path / "markers"
    folder.mkdir()
    strace_binary = f"{folder} strace"

    _, log, _ = _run_availability_step(tmp_path, strace_binary)

    assert f"No file at {strace_binary}" in log
    assert not any(line.endswith(str(folder)) for line in log.splitlines()), log


@pytest.mark.parametrize("folder", ["bin", "bin dir", "bin  dir", "$HOME", "a'b'c"])
def test_a_present_strace_binary_passes_the_availability_step(tmp_path, folder):
    # A folder named '$HOME' or "a'b'c" is found only if the step reads the
    # path as one literal word
    binary = tmp_path / folder / "strace"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\necho stand-in strace 9.9\n")
    binary.chmod(0o755)

    status, log, files = _run_availability_step(tmp_path, str(binary))

    assert status == 0
    assert f"strace found at: {binary}" in log
    assert "stand-in strace 9.9" in log
    assert "not found" not in log
    assert files == [SETUP_LOG, SETUP_ERR_LOG]

"""GDB's availability step reads the binary that gdb_binary names.

The step runs before the debugged service starts. When that binary is missing,
its setup log names it, lists that one path and names the gdb on PATH, and the
step still ends with status 0; a binary that is present is found and asked for
its version, also when its path holds a space, '$' or a quote. The environment
is set up through setup_environment with the real command builder, and the
generated step is run with bash, with the container's logs folder moved into
the test's folder.
"""

import os
import shlex
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import GdbEnvironment

SERVICE = "server"
SETUP_LOG = f"{SERVICE}_gdb_exec_env_setup.log"
SETUP_ERR_LOG = f"{SETUP_LOG}.err"


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def _stand_in(path, text):
    """Write an executable shell script at path that prints text."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho {text}\n")
    path.chmod(0o755)
    return path


def _run_availability_step(tmp_path, gdb_binary, path=None):
    """Set gdb up with gdb_binary, run its availability step with bash.

    Args:
        tmp_path: The test's folder.
        gdb_binary: The configured gdb binary.
        path: The step's PATH, or None for the test process's own.

    Returns:
        The step's exit status, its setup log's text and the names of the
        files the step left in the logs folder.
    """
    env = GdbEnvironment(
        GdbConfig(gdb_binary=gdb_binary),
        str(tmp_path / "out"),
        "execution_environment",
        "gdb",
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
        if "# Check GDB availability and setup" in command
    ]
    logs = tmp_path / "logs"
    logs.mkdir()
    # The entrypoint evals a multi-line step and then handles its status, so
    # the step is eval'd the same way: a step that exits the shell leaves no
    # status line. The step's log paths are bare words, so the test's folder
    # goes in quoted: pytest's folder may hold a space. The C locale keeps ls's
    # messages in English. The step runs in a folder of its own, so a relative
    # path such as '-x' names nothing pytest's folder holds.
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
        env={**os.environ, "LC_ALL": "C", "PATH": path or os.environ["PATH"]},
        cwd=workdir,
    )
    (status_line,) = [
        line for line in result.stdout.splitlines() if line.startswith("step status ")
    ]
    return (
        int(status_line.split()[-1]),
        (logs / SETUP_LOG).read_text(),
        sorted(entry.name for entry in logs.iterdir()),
    )


@pytest.mark.parametrize(
    "gdb_binary",
    [
        "/nonexistent/gdb",
        "/no such/gdb",
        "/no  such/gdb",
        "$HOME/gdb",
        "-x",
        "-v",
        "-p",
        "-V",
        "--",
    ],
)
def test_a_missing_gdb_binary_is_named_in_the_setup_log(tmp_path, gdb_binary):
    # Two spaces stay two only if the echoed messages are quoted, and '$HOME'
    # stays as written only if nothing in the step expands it. A value that
    # starts with '-' is looked up and listed as a name, never read as an
    # option: read as `command`'s own option, '-v', '-p', '-V' or '--' leaves
    # it no name to look up, and it reports the binary as found.
    other_gdb = _stand_in(tmp_path / "path" / "gdb", "the gdb on PATH")

    status, log, files = _run_availability_step(
        tmp_path,
        gdb_binary,
        path=f"{other_gdb.parent}{os.pathsep}{os.environ['PATH']}",
    )

    # A missing gdb does not fail the step, so the pre-run phase goes on
    assert status == 0
    lines = log.splitlines()
    assert lines[0] == f"ERROR: GDB not found at {gdb_binary}"
    assert "GDB found at" not in log
    # ls's own refusal reaches the log, then the step's line, then the gdb on
    # PATH (not gdb's default path), then the gdb package (whatever the host's
    # dpkg says, or its fallback)
    (refusal,) = [
        i for i, line in enumerate(lines) if "No such file or directory" in line
    ]
    (no_file,) = [
        i for i, line in enumerate(lines) if line == f"No file at {gdb_binary}"
    ]
    (path_line,) = [
        i for i, line in enumerate(lines) if line == f"gdb on PATH: {other_gdb}"
    ]
    assert refusal < no_file < path_line
    assert "gdb" in lines[path_line + 1]
    assert files == [SETUP_LOG, SETUP_ERR_LOG]


def test_the_setup_log_says_none_when_path_holds_no_gdb(tmp_path):
    # A PATH of the step's own tools alone, since the host may have a gdb
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("touch", "ls", "grep"):
        (tools / name).symlink_to(shutil.which(name))

    _, log, _ = _run_availability_step(tmp_path, "/nonexistent/gdb", path=str(tools))

    assert "gdb on PATH: none" in log.splitlines()


def test_a_folder_named_as_the_binary_is_listed_as_itself(tmp_path):
    folder = tmp_path / "binary"
    folder.mkdir()
    (folder / "inner-file").write_text("")

    status, log, _ = _run_availability_step(tmp_path, str(folder))

    assert status == 0
    assert f"ERROR: GDB not found at {folder}" in log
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
    gdb_binary = f"{folder} gdb"

    _, log, _ = _run_availability_step(tmp_path, gdb_binary)

    assert f"No file at {gdb_binary}" in log
    assert not any(line.endswith(str(folder)) for line in log.splitlines()), log


@pytest.mark.parametrize("folder", ["bin", "bin dir", "bin  dir", "$HOME", "a'b'c"])
def test_a_present_gdb_binary_passes_the_availability_step(tmp_path, folder):
    # A folder named '$HOME' or "a'b'c" is found only if the step reads the
    # path as one literal word
    binary = _stand_in(tmp_path / folder / "gdb", "stand-in gdb 9.9")

    status, log, files = _run_availability_step(tmp_path, str(binary))

    assert status == 0
    assert f"GDB found at: {binary}" in log
    assert "stand-in gdb 9.9" in log
    assert "not found" not in log
    assert files == [SETUP_LOG, SETUP_ERR_LOG]

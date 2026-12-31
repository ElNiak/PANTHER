"""Each wrapping execution environment hands the service its to_command as the wrapper.

The environments are set up through setup_environment with the real command
builder. The wrapper a run uses is the text the generated pre-run commands write
to the service's wrapper file, which the entrypoint reads and in which it
replaces "$@" with the service's command.
"""

import logging
import platform
import re
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import GdbEnvironment
from panther.plugins.environments.execution_environment.gperf_cpu.config_schema import (
    GperfCpuConfig,
)
from panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu import (
    GperfCpuEnvironment,
)
from panther.plugins.environments.execution_environment.gperf_heap.config_schema import (
    GperfHeapConfig,
)
from panther.plugins.environments.execution_environment.gperf_heap.gperf_heap import (
    GperfHeapEnvironment,
)
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (
    HelgrindEnvironment,
)
from panther.plugins.environments.execution_environment.iterations.config_schema import (
    IterationsConfig,
)
from panther.plugins.environments.execution_environment.iterations.iterations import (
    IterationsEnvironment,
)
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (
    MemcheckEnvironment,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

SERVICE = "server"
TIMESTAMP = "ts1"
WRAPPER_FILE = f"/app/logs/{SERVICE}_exec_env_wrappers.txt"
WRAPPER_WRITE = re.compile(
    r"cat > " + re.escape(WRAPPER_FILE) + r" << 'EOF'\n(.*?)\nEOF", re.S
)
# One generated wrapper-file write: its comment line through the heredoc's EOF.
# The pre-run command that holds it can hold other setup steps too (a setup
# step may hold commands a unit test must never run), so the tests run only
# these blocks.
WRAPPER_WRITE_BLOCK = re.compile(
    r"# Write \w+ wrapper to wrapper file for " + re.escape(SERVICE) + r"\n.*?\nEOF\n",
    re.S,
)


def _service():
    """Return a service manager with the attributes the environments read."""
    return SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )


def _set_up(env, service):
    """Set the environment up for one service, recording each modification.

    The recorder calls through to the real modify_service_commands, so the
    service's commands hold what a run would get.
    """
    real = env.modify_service_commands
    recorded = []

    def recorder(target, modification_type, modifications):
        recorded.append(modification_type)
        return real(target, modification_type, modifications)

    env.modify_service_commands = recorder
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    return recorded


def _set_up_logged(env, service, caplog):
    """Set the environment up for one service, capturing its log records.

    An environment's logger does not propagate, so caplog's handler is attached
    to it for the setup only.
    """
    env.logger.addHandler(caplog.handler)
    try:
        return _set_up(env, service)
    finally:
        env.logger.removeHandler(caplog.handler)


def _replacement_warnings(caplog):
    """Return every WARNING message logged at setup about a replaced wrapper."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "only the last wrapping environment runs" in record.getMessage()
    ]


def _wrapper_writes(service):
    """Return each pre-run command that writes the wrapper file, with its text."""
    return [
        (command, match.group(1))
        for command in service.run_cmd["pre_run_cmds"]
        for match in WRAPPER_WRITE.finditer(command)
    ]


def _strace(tmp_path, target_platform=None):
    return StraceEnvironment(
        StraceConfig(),
        str(tmp_path),
        "execution_environment",
        "strace",
        EventManager(),
        target_platform=target_platform,
    )


def _gdb(tmp_path, config=None):
    return GdbEnvironment(
        config or GdbConfig(),
        str(tmp_path),
        "execution_environment",
        "gdb",
        EventManager(),
    )


@pytest.mark.parametrize(
    "target_platform, machine, kernel_stack",
    [
        ("linux/arm64", "x86_64", ""),
        ("linux/arm/v7", "x86_64", ""),
        ("linux/amd64", "arm64", "-k "),
        (None, "arm64", "-k "),
    ],
)
def test_strace_wraps_the_service_with_its_to_command(
    tmp_path, monkeypatch, target_platform, machine, kernel_stack
):
    # strace adds -k (kernel stacks, on by default) only for an x86 image; no
    # platform reads as linux/amd64. The machine PANTHER runs on is the other
    # kind, so it cannot decide.
    monkeypatch.setattr(platform, "machine", lambda: machine)
    env = _strace(tmp_path, target_platform)
    service = _service()

    recorded = _set_up(env, service)

    log_file = f"/app/logs/{SERVICE}_strace_log_{TIMESTAMP}.log"
    [(_, wrapper)] = _wrapper_writes(service)
    assert "strace_wrapper" in recorded
    assert wrapper == env.to_command(output_file=log_file) + ' "$@"'
    assert wrapper == (
        f"/usr/bin/strace -o {log_file} {kernel_stack}-tt -yy -f -e trace=all -- "
        '"$@"'
    )
    assert wrapper.count('"$@"') == 1
    assert f"mkdir -p /app/logs; touch {log_file}" in service.run_cmd["pre_run_cmds"]


def test_gdb_wraps_the_service_with_its_to_command_under_its_timeout(tmp_path):
    env = _gdb(tmp_path)
    service = _service()

    recorded = _set_up(env, service)

    script_file = f"/app/logs/{SERVICE}_gdb_script_{TIMESTAMP}.gdb"
    [(_, wrapper)] = _wrapper_writes(service)
    assert "gdb_wrapper" in recorded
    assert wrapper == env.to_command(script_file) + ' "$@"'
    assert wrapper == (
        f"timeout 300 /usr/bin/gdb --batch --quiet --command={script_file} "
        '-ex deliver_and_exit --args "$@"'
    )
    assert wrapper.count('"$@"') == 1


def test_gdb_without_an_execution_timeout_wraps_the_service_unbounded(tmp_path):
    env = _gdb(tmp_path, GdbConfig(execution_timeout=0))
    service = _service()

    _set_up(env, service)

    script_file = f"/app/logs/{SERVICE}_gdb_script_{TIMESTAMP}.gdb"
    [(_, wrapper)] = _wrapper_writes(service)
    assert wrapper == (
        f"/usr/bin/gdb --batch --quiet --command={script_file} "
        '-ex deliver_and_exit --args "$@"'
    )


def test_the_last_wrapping_environment_wins_and_the_setup_log_warns(tmp_path, caplog):
    service = _service()
    _set_up_logged(_strace(tmp_path / "strace"), service, caplog)
    _set_up_logged(_gdb(tmp_path / "gdb"), service, caplog)
    writes = _wrapper_writes(service)
    assert [text.split()[0] for _, text in writes] == ["/usr/bin/strace", "timeout"]
    # The setup itself warns once, naming both environments.
    assert _replacement_warnings(caplog) == [
        f"The gdb wrapper replaces the strace wrapper of service {SERVICE}; "
        "only the last wrapping environment runs"
    ]

    # Run only the two wrapper-file writes, never the rest of the setup.
    blocks = [
        block.group(0)
        for command, _ in writes
        for block in WRAPPER_WRITE_BLOCK.finditer(command)
    ]
    assert len(blocks) == 2
    logs = tmp_path / "logs"
    logs.mkdir()
    script = "\n".join(blocks).replace("/app/logs", str(logs))
    assert "sudo" not in script and "core_pattern" not in script
    subprocess.run(["bash", "-c", script], check=True, capture_output=True)

    wrapper = (logs / f"{SERVICE}_exec_env_wrappers.txt").read_text()
    assert wrapper == writes[-1][1].replace("/app/logs", str(logs)) + "\n"
    warnings = [
        line
        for line in (logs / f"{SERVICE}_exec_env_setup.log").read_text().splitlines()
        if line.startswith("WARNING")
    ]
    assert warnings == [
        f"WARNING: the gdb wrapper replaces the wrapper already in "
        f"{logs}/{SERVICE}_exec_env_wrappers.txt; only the last wrapping "
        "environment runs"
    ]


def _gperf_cpu(tmp_path):
    return GperfCpuEnvironment(
        GperfCpuConfig(),
        str(tmp_path),
        "execution_environment",
        "gperf_cpu",
        EventManager(),
    )


def _gperf_heap(tmp_path):
    return GperfHeapEnvironment(
        GperfHeapConfig(),
        str(tmp_path),
        "execution_environment",
        "gperf_heap",
        EventManager(),
    )


def test_gperf_cpu_wraps_the_service_with_its_to_command(tmp_path):
    env = _gperf_cpu(tmp_path)
    service = _service()

    recorded = _set_up(env, service)

    profile_file = f"/app/logs/{SERVICE}_cpu_profile_{TIMESTAMP}.prof"
    [(_, wrapper)] = _wrapper_writes(service)
    assert "gperf_cpu_wrapper" in recorded
    assert wrapper == env.to_command(output_file=profile_file) + ' "$@"'
    assert wrapper == (
        "env LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libprofiler.so.0 "
        f'CPUPROFILE={profile_file} "$@"'
    )
    assert wrapper.count('"$@"') == 1


def test_gperf_heap_wraps_the_service_with_its_to_command(tmp_path):
    env = _gperf_heap(tmp_path)
    service = _service()

    recorded = _set_up(env, service)

    profile_prefix = f"/app/logs/{SERVICE}_heap_profile_{TIMESTAMP}.prof"
    [(_, wrapper)] = _wrapper_writes(service)
    assert recorded == ["gperf_heap_wrapper", "gperf_heap_post_processing"]
    assert wrapper == env.to_command(output_file=profile_prefix) + ' "$@"'
    assert wrapper == (
        f"env HEAPPROFILE={profile_prefix} "
        "LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libtcmalloc_and_profiler.so.4"
        ':$LD_PRELOAD HEAP_PROFILE_TIME_INTERVAL=10 "$@"'
    )
    assert wrapper.count('"$@"') == 1


def test_strace_after_gperf_cpu_wins_and_the_setup_log_warns(
    tmp_path, monkeypatch, caplog
):
    # Three shipped tests list gperf_cpu, then strace.
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    service = _service()
    _set_up_logged(_gperf_cpu(tmp_path / "gperf_cpu"), service, caplog)
    _set_up_logged(_strace(tmp_path / "strace"), service, caplog)
    writes = _wrapper_writes(service)
    assert [text.split()[0] for _, text in writes] == ["env", "/usr/bin/strace"]
    # The setup itself warns once, naming both environments.
    assert _replacement_warnings(caplog) == [
        f"The strace wrapper replaces the gperf_cpu wrapper of service {SERVICE}; "
        "only the last wrapping environment runs"
    ]

    # Run only the two wrapper-file writes, never the rest of the setup.
    blocks = [
        block.group(0)
        for command, _ in writes
        for block in WRAPPER_WRITE_BLOCK.finditer(command)
    ]
    assert len(blocks) == 2
    logs = tmp_path / "logs"
    logs.mkdir()
    script = "\n".join(blocks).replace("/app/logs", str(logs))
    assert "sudo" not in script and "core_pattern" not in script
    subprocess.run(["bash", "-c", script], check=True, capture_output=True)

    wrapper = (logs / f"{SERVICE}_exec_env_wrappers.txt").read_text()
    assert wrapper == writes[-1][1].replace("/app/logs", str(logs)) + "\n"
    warnings = [
        line
        for line in (logs / f"{SERVICE}_exec_env_setup.log").read_text().splitlines()
        if line.startswith("WARNING")
    ]
    assert warnings == [
        f"WARNING: the strace wrapper replaces the wrapper already in "
        f"{logs}/{SERVICE}_exec_env_wrappers.txt; only the last wrapping "
        "environment runs"
    ]


def _memcheck(tmp_path):
    return MemcheckEnvironment(
        MemcheckConfig(),
        str(tmp_path),
        "execution_environment",
        "memcheck",
        EventManager(),
    )


def _helgrind(tmp_path, config=None):
    return HelgrindEnvironment(
        config or HelgrindConfig(),
        str(tmp_path),
        "execution_environment",
        "helgrind",
        EventManager(),
    )


def _analysis_guards(commands, log_file):
    """Return the commands whose post-processing guard reads log_file."""
    return [
        command for command in commands if f'if [ -f "{log_file}" ]; then' in command
    ]


@pytest.mark.parametrize(
    "make_env, tool, binary",
    [(_memcheck, "memcheck", "valgrind"), (_helgrind, "helgrind", "/usr/bin/valgrind")],
)
def test_valgrind_wraps_the_service_and_its_analysis_reads_valgrind_log(
    tmp_path, make_env, tool, binary
):
    env = make_env(tmp_path)
    service = _service()

    recorded = _set_up(env, service)

    log_file = f"/app/logs/{SERVICE}_{tool}_log_{TIMESTAMP}.log"
    [(_, wrapper)] = _wrapper_writes(service)
    assert f"{tool}_wrapper" in recorded
    assert wrapper == env.to_command(output_file=log_file) + ' "$@"'
    # The entrypoint checks the wrapper's first word with command -v.
    assert wrapper.startswith(f"{binary} --tool={tool} --log-file={log_file} ")
    assert wrapper.endswith(' "$@"')
    assert wrapper.count('"$@"') == 1
    # The analysis runs after the service and reads the log valgrind writes.
    assert _analysis_guards(service.run_cmd["post_run_cmds"], log_file)
    assert not _analysis_guards(service.run_cmd["pre_run_cmds"], log_file)


def test_helgrind_wraps_the_service_with_its_configured_valgrind(tmp_path):
    env = _helgrind(tmp_path, HelgrindConfig(valgrind_binary="/opt/vg/bin/valgrind"))
    service = _service()

    _set_up(env, service)

    [(_, wrapper)] = _wrapper_writes(service)
    assert wrapper.split()[0] == "/opt/vg/bin/valgrind"


def _iterations(tmp_path, config=None):
    return IterationsEnvironment(
        config or IterationsConfig(iterations=3),
        str(tmp_path),
        "execution_environment",
        "iterations",
        EventManager(),
    )


def test_iterations_wraps_the_service_with_its_to_command(tmp_path):
    env = _iterations(tmp_path)
    service = _service()

    recorded = _set_up(env, service)

    [(_, wrapper)] = _wrapper_writes(service)
    assert "iterations_wrapper" in recorded
    assert wrapper == env.to_command(service_name=SERVICE) + ' "$@"'
    assert wrapper == f'/tmp/iterations_wrapper_{SERVICE}.sh "$@"'
    assert wrapper.count('"$@"') == 1
    # The setup step writes the script the wrapper names, before the wrapper,
    # through a temporary file it then moves onto that name.
    [script_write] = [c for c in service.run_cmd["pre_run_cmds"] if "ITER_EOF" in c]
    script = f"/tmp/iterations_wrapper_{SERVICE}.sh"
    assert f"cat > {script}.tmp << 'ITER_EOF'" in script_write
    assert f"mv -f {script}.tmp {script}" in script_write


def test_a_single_iteration_does_not_wrap_the_service(tmp_path):
    env = _iterations(tmp_path, IterationsConfig(iterations=1))
    service = _service()

    recorded = _set_up(env, service)

    assert env.to_command(service_name=SERVICE) == ""
    assert _wrapper_writes(service) == []
    assert recorded == []


@pytest.mark.parametrize(
    "make_env",
    [_strace, _gdb, _gperf_cpu, _gperf_heap, _memcheck, _helgrind, _iterations],
)
@pytest.mark.parametrize("machine", ["arm64", "x86_64"])
def test_one_wrapping_environment_set_up_alone_logs_no_replacement_warning(
    tmp_path, monkeypatch, caplog, make_env, machine
):
    monkeypatch.setattr(platform, "machine", lambda: machine)
    service = _service()

    _set_up_logged(make_env(tmp_path), service, caplog)

    assert len(_wrapper_writes(service)) == 1
    assert _replacement_warnings(caplog) == []


def test_three_stacked_environments_warn_once_per_replaced_wrapper(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    service = _service()
    _set_up_logged(_strace(tmp_path / "strace"), service, caplog)
    _set_up_logged(_gperf_cpu(tmp_path / "gperf_cpu"), service, caplog)
    _set_up_logged(_gdb(tmp_path / "gdb"), service, caplog)
    writes = _wrapper_writes(service)
    assert [text.split()[0] for _, text in writes] == [
        "/usr/bin/strace",
        "env",
        "timeout",
    ]
    # Each later wrapper names the one it replaces, not the first one.
    assert _replacement_warnings(caplog) == [
        f"The gperf_cpu wrapper replaces the strace wrapper of service {SERVICE}; "
        "only the last wrapping environment runs",
        f"The gdb wrapper replaces the gperf_cpu wrapper of service {SERVICE}; "
        "only the last wrapping environment runs",
    ]
    # The replaced strace still analyses its log after the run.
    strace_log = f"/app/logs/{SERVICE}_strace_log_{TIMESTAMP}.log"
    assert _analysis_guards(service.run_cmd["post_run_cmds"], strace_log)

    # Run only the three wrapper-file writes, never the rest of the setup.
    blocks = [
        block.group(0)
        for command, _ in writes
        for block in WRAPPER_WRITE_BLOCK.finditer(command)
    ]
    assert len(blocks) == 3
    logs = tmp_path / "logs"
    logs.mkdir()
    script = "\n".join(blocks).replace("/app/logs", str(logs))
    assert "sudo" not in script and "core_pattern" not in script
    subprocess.run(["bash", "-c", script], check=True, capture_output=True)

    wrapper = (logs / f"{SERVICE}_exec_env_wrappers.txt").read_text()
    assert wrapper == writes[-1][1].replace("/app/logs", str(logs)) + "\n"
    warnings = [
        line
        for line in (logs / f"{SERVICE}_exec_env_setup.log").read_text().splitlines()
        if line.startswith("WARNING")
    ]
    assert warnings == [
        f"WARNING: the {name} wrapper replaces the wrapper already in "
        f"{logs}/{SERVICE}_exec_env_wrappers.txt; only the last wrapping "
        "environment runs"
        for name in ["gperf_cpu", "gdb"]
    ]


def test_a_single_iteration_after_strace_keeps_strace_and_does_not_warn(
    tmp_path, caplog
):
    service = _service()
    _set_up_logged(_strace(tmp_path / "strace"), service, caplog)
    _set_up_logged(
        _iterations(tmp_path / "iterations", IterationsConfig(iterations=1)),
        service,
        caplog,
    )

    [(_, wrapper)] = _wrapper_writes(service)
    assert wrapper.split()[0] == "/usr/bin/strace"
    assert _replacement_warnings(caplog) == []


def _built_service_config(**implementation):
    """Return the server's service config as the experiment builder makes it.

    The builder is the loader's step that keeps only the declared
    implementation fields on the implementation.
    """
    experiment = ExperimentBuilder().build(
        {
            "tests": [
                {
                    "name": "test1",
                    "network_environment": {"type": "docker_compose"},
                    "services": {
                        SERVICE: {
                            "implementation": {
                                "name": "picoquic",
                                "type": "iut",
                                **implementation,
                            },
                            "protocol": {
                                "name": "quic",
                                "version": "rfc9000",
                                "role": "server",
                            },
                        }
                    },
                }
            ]
        }
    )
    return experiment.tests[0].services[SERVICE]


@pytest.mark.parametrize("make_env", [_gperf_cpu, _gperf_heap])
def test_strace_stays_on_a_service_whose_config_turns_gperf_off(
    tmp_path, caplog, make_env
):
    service = _service()
    service.service_config_to_test = _built_service_config(gperf_compatible=False)
    _set_up_logged(_strace(tmp_path / "strace"), service, caplog)
    _set_up_logged(make_env(tmp_path / "later"), service, caplog)

    [(_, wrapper)] = _wrapper_writes(service)
    assert wrapper.split()[0] == "/usr/bin/strace"
    assert _replacement_warnings(caplog) == []


def test_strace_stays_on_a_service_whose_config_turns_gdb_off(tmp_path, caplog):
    """A config's implementation section turns gdb off for its service.

    The builder keeps the declared debug_compatible on the implementation, and
    gdb skips a service whose implementation sets it to false, so the earlier
    strace wrapper stays and no replacement is warned of.
    """
    service = _service()
    service.service_config_to_test = _built_service_config(debug_compatible=False)
    _set_up_logged(_strace(tmp_path / "strace"), service, caplog)
    _set_up_logged(_gdb(tmp_path / "gdb"), service, caplog)

    [(_, wrapper)] = _wrapper_writes(service)
    assert wrapper.split()[0] == "/usr/bin/strace"
    assert _replacement_warnings(caplog) == []

"""A command under a tool that reports at its end is stopped before the collection.

Memcheck, Helgrind, gdb and gperf's heap profiler write their reports once the
command they wrap has ended. When the test ends first, PANTHER asks the start
script to end the command as its run timeout would, and waits at most 30 seconds
for the script's post-run commands. The container then stays up, and the
command's output files stay as they were, so the test's verdict, the services'
health and their exit codes are those of a test in which nothing is stopped.

The start scripts are rendered from the real template and run in the host's bash:
/app and /proc move under the test's directory, and stand-ins replace setsid, the
timeout command and the long sleep. Docker is replaced by a class that holds those
scripts as its containers. The tests of the waiting itself replace the clock.
"""

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.models import GlobalConfig, TestConfig
from panther.core.events.environment.emitter import EnvironmentEventEmitter
from panther.core.observer.management.event_manager import EventManager
from panther.core.outputs.service_health_analyzer import ServiceHealthAnalyzer
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.plugins.environments.execution_environment.command_generation_utils import (  # noqa: E501
    create_execution_environment_builder,
)
from panther.plugins.environments.execution_environment.gdb.config_schema import (  # noqa: E501
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import (  # noqa: E501
    GdbEnvironment,
)
from panther.plugins.environments.execution_environment.gperf_heap.config_schema import (  # noqa: E501
    GperfHeapConfig,
)
from panther.plugins.environments.execution_environment.gperf_heap.gperf_heap import (  # noqa: E501
    GperfHeapEnvironment,
)
from panther.plugins.environments.execution_environment.helgrind.config_schema import (  # noqa: E501
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (  # noqa: E501
    HelgrindEnvironment,
)
from panther.plugins.environments.execution_environment.iterations.config_schema import (  # noqa: E501
    IterationsConfig,
)
from panther.plugins.environments.execution_environment.iterations.iterations import (  # noqa: E501
    IterationsEnvironment,
)
from panther.plugins.environments.execution_environment.memcheck.config_schema import (  # noqa: E501
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (  # noqa: E501
    MemcheckEnvironment,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (  # noqa: E501
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (  # noqa: E501
    StraceEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose import (
    docker_compose_output_manager as output_module,
)
from panther.plugins.environments.network_environment.docker_compose.background_service_monitor import (  # noqa: E501
    BackgroundServiceMonitor,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (  # noqa: E501
    DockerComposeOutputManager,
)
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.services.service_event_mixin import ServiceManagerEventMixin
from panther.plugins.services.services_interface import IServiceManager
from panther.plugins.services.testers.tester_interface import ITesterManager

BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="the start script runs in bash")
REAL_TIMEOUT = shutil.which("timeout")
REAL_SLEEP = shutil.which("sleep")
IVY_GRADER = (
    Path(output_module.__file__).parents[3]
    / "services/testers/panther_ivy/ivy_analysis_mixin.py"
)
#: How long a test waits for a script before it fails
PATIENCE = 30
RUN_TIMEOUT = 100
TOOLS = ("memcheck", "helgrind", "gdb", "gperf_heap")
STOP = "PANTHER's stop request:"
ENVIRONMENTS = {
    "gdb": (GdbEnvironment, GdbConfig),
    "gperf_heap": (GperfHeapEnvironment, GperfHeapConfig),
    "helgrind": (HelgrindEnvironment, HelgrindConfig),
    "iterations": (IterationsEnvironment, IterationsConfig),
    "memcheck": (MemcheckEnvironment, MemcheckConfig),
    "strace": (StraceEnvironment, StraceConfig),
}
#: One write of a service's wrapper file, from its comment to its end
WRAPPER_WRITE = re.compile(r"# Write \w+ wrapper to wrapper file for .*?\nEOF\n", re.S)

# Each stand-in's process shows, in the moved /proc, that it catches SIGALRM.
SHOWS_ITSELF = (
    'mkdir -p "$PROC/$$"\n'
    'printf "Name:\\t%s\\nSigCgt:\\t%s\\n" "${1:-timeout}" "${2:-0000000000002000}"'
    ' > "$PROC/$$/status"\n'
)
STAND_INS = {
    "hostname": "echo 10.0.0.9\n",
    "getent": "exit 2\n",
    "nslookup": "exit 1\n",
    "ping": "exit 1\n",
    "ldd": "exit 0\n",
    "setsid": 'exec "$@"\n',
    # Ends its program with SIGTERM at SIGALRM, then exits 124, as GNU timeout
    # does; hands a SIGTERM of its own on
    "timeout": (
        "shift\n"
        '"$@" &\n'
        "child=$!\n"
        "trap 'kill -TERM $child; wait $child; exit 124' ALRM TERM\n"
        f"( set --; {SHOWS_ITSELF})\n"
        "wait $child\n"
    ),
    # A pause is short; the wait that keeps the container up lasts until the
    # test lets it go
    "sleep": (
        'if [[ "$1" == 0.* ]]; then exec "$REAL_SLEEP" 0.02; fi\n'
        'echo "$1" >> "$HOLDS"\n'
        "for (( i = 0; i < 3000; i++ )); do\n"
        '  [[ -e "$LET_GO" ]] && exit 0\n'
        '  "$REAL_SLEEP" 0.01\n'
        "done\n"
    ),
}

# A command under the tool: it serves until SIGTERM, then says two things that a
# grade would take for a failure, writes its log and dies by the signal.
WRAPPED = """
echo serving
echo ready > "$1/started"
trap 'echo "exited with code 7"; echo "ERROR: killed: Connection refused" >&2
      echo "ERROR SUMMARY: 3 errors" > "$1/tool.log"; trap - TERM; kill -TERM $$' TERM
for (( i = 0; i < 3000; i++ )); do "$REAL_SLEEP" 0.01; done
"""
REPORT = "test -s {logs}/tool.log && cp {logs}/tool.log {logs}/report.txt"


class Service(ServiceManagerEventMixin, IServiceManager):
    """A service manager with the members the render, the grade and the ask read."""

    def __init__(self, name, run_cmd, post_run_cmds=(), tools=(), role="server"):
        """Set the run command and the post-run commands, and add the tools."""
        IPlugin.__init__(self)
        self.service_name = name
        self.implementation_name = "picoquic"
        self.environments = {}
        self.volumes = []
        self.role = role
        self._test_context = None
        self.service_config_to_test = SimpleNamespace(
            ports=[], implementation=SimpleNamespace()
        )
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [],
            "post_run_cmds": list(post_run_cmds),
            "run_cmd": run_cmd,
        }
        for tool in tools:
            self.run_under(tool)

    def run_under(self, tool, wrapper="env"):
        """Wrap the command as a tool's environment does; env stands in for it."""
        builder = create_execution_environment_builder(
            service=self,
            environment_name=tool,
            timestamp="now",
            register_output_callback=lambda *_args, **_kwargs: None,
        )
        builder.add_wrapper_command(main_command_wrapper=wrapper)
        builder.build_and_apply(
            lambda _service, _kind, added: self.run_cmd["pre_run_cmds"].extend(
                added["pre_run_cmds"]
            )
        )

    def is_tester(self):
        """Tell that the service is an implementation under test."""
        return False

    def get_output_patterns(self):
        """Return the two output files the grades read."""
        return [("stdout", "runtime/stdout.log"), ("stderr", "runtime/stderr.log")]


def command(binary, args="", timeout=RUN_TIMEOUT):
    """Return a run command in the shape a service manager gives."""
    return {
        "working_dir": "",
        "command_binary": binary,
        "command_args": args,
        "timeout": timeout,
        "environment": {},
    }


class Containers:
    """Docker, whose containers are start scripts that run in the host's bash."""

    def __init__(self, tmp_path):
        """Lay out the folders and the stand-ins."""
        self.tmp_path = tmp_path
        self.test_dir = tmp_path / "experiment" / "0_test"
        self.proc = tmp_path / "proc"
        self.let_go = tmp_path / "let_go"
        self.holds = tmp_path / "holds"
        self.processes = {}
        self.commands = []
        self.monitor = None
        bin_dir = tmp_path / "bin"
        for folder in (self.test_dir, self.proc, bin_dir, tmp_path / "home"):
            folder.mkdir(parents=True)
        for name, body in STAND_INS.items():
            self.stand_in(name, body)
        self.settings = {
            "PATH": os.pathsep.join(
                [str(bin_dir), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
            ),
            "HOME": str(tmp_path / "home"),
            "PROC": str(self.proc),
            "HOLDS": str(self.holds),
            "LET_GO": str(self.let_go),
            "REAL_SLEEP": REAL_SLEEP,
            "REAL_TIMEOUT": REAL_TIMEOUT or "",
        }
        self.environment = DockerComposeEnvironment(
            env_config_to_test=DockerComposeConfig(),
            output_dir=str(self.test_dir),
            env_type="network_environment",
            env_sub_type="docker_compose",
            event_manager=EventManager(),
        )
        self.environment.execute_docker_command = self.execute_docker_command

    def stand_in(self, name, body):
        """Write a program of the test's PATH."""
        path = self.tmp_path / "bin" / name
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)

    def program(self, name, body):
        """Write a program that a service runs, and return its path."""
        path = self.tmp_path / f"{name}.sh"
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)
        return str(path)

    def logs(self, name):
        """Return a service's folder of logs."""
        return self.test_dir / "logs" / name

    def script(self, service):
        """Render a service's start script and return its path."""
        logs = self.logs(service.service_name)
        logs.mkdir(parents=True, exist_ok=True)
        rendered = self.tmp_path / f"entrypoint_{service.service_name}.sh"
        self.environment.generate_entrypoint_with_structured_args(
            service,
            {"output_dir": str(self.tmp_path), "log_dir": str(logs)},
            "run_timestamp",
            rendered,
            rendered,
        )
        rendered.write_text(
            rendered.read_text()
            .replace("/app/logs", str(logs))
            .replace("/app", str(self.tmp_path / "container"))
            .replace("/proc/$1/status", f"{self.proc}/$1/status")
        )
        return rendered

    def set_services(self, *services):
        """Give the environment its services, as its set-up does."""
        self.environment.services_managers = list(services)
        self.environment.initialize(None, self.test_dir, EventManager(), None)
        self.environment.output_manager.docker_executor = self.environment

    def start(self, service, **settings):
        """Start a service's container."""
        script = self.script(service)
        with open(self.tmp_path / f"{service.service_name}.trace", "wb") as trace:
            self.processes[service.service_name] = subprocess.Popen(
                [BASH, str(script)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=trace,
                cwd=self.tmp_path,
                env={**self.settings, **settings},
                start_new_session=True,
            )

    def until(self, condition, what, name="picoquic_server"):
        """Wait until a condition holds.

        Fails when the start script of the service ends first, or when
        the patience does.
        """
        limit = time.monotonic() + PATIENCE
        while True:
            ended = self.processes[name].poll() is not None
            if condition():
                return
            assert not ended, f"the start script ended before: {what}"
            assert time.monotonic() < limit, f"never came: {what}"
            time.sleep(0.01)

    def entrypoint_log(self, name):
        """Return what a start script has logged, without the times."""
        path = self.logs(name) / f"{name}_entrypoint.log"
        text = path.read_text() if path.exists() else ""
        return re.sub(r"(?m)^\[[^]]*\] ", "", text)

    def execute_docker_command(self, docker_args, timeout=300, check=True, **_kwargs):
        """Answer a docker command about the containers."""
        self.commands.append(list(docker_args))
        if self.monitor is not None and self.monitor.monitoring_active:
            monitor, self.monitor = self.monitor, None
            monitor._check_health()
            self.monitor = monitor
        verb, name = docker_args[0], docker_args[-1]
        if verb == "ps":
            named = next(arg for arg in docker_args if arg.startswith("name="))
            name = named.removeprefix("name=").strip("^$")
        process = self.processes.get(name)
        exit_code = process.poll() if process else None
        up = process is not None and exit_code is None
        said = ""
        if verb == "ps":
            said = f"{name}\n" if up or (process and "-a" in docker_args) else ""
        elif verb == "kill":
            for each in docker_args[2:]:
                self.processes[each].send_signal(signal.SIGUSR1)
            said = "\n".join(docker_args[2:])
        elif verb == "inspect" and "{{.State.Running}}" in docker_args:
            said = str(up).lower()
        elif verb == "inspect" and "-f" in docker_args:
            said = "running 0" if up else f"exited {exit_code}"
        elif verb == "inspect":
            state = {
                "Status": "running" if up else "exited",
                "Running": up,
                "ExitCode": 0 if up else exit_code,
            }
            said = json.dumps([{"State": state, "RestartCount": 0}])
        return SimpleNamespace(
            stdout=said, stderr="", returncode=0 if said else 1, command=docker_args
        )

    def end(self):
        """End every container and what it started, and nothing else.

        Each script leads a session of its own. The number of one that was
        not waited for is still its own, and so is its group's. A timeout
        command left over, which may lead another group, is ended only while
        its number is one of these sessions'.
        """
        self.let_go.touch()
        sessions = {process.pid for process in self.processes.values()}
        for process in self.processes.values():
            if process.poll() is None:
                # macOS refuses the signal when the group has just ended
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(PATIENCE)
        for shown in self.proc.iterdir():
            number = int(shown.name)
            try:
                if os.getsid(number) in sessions:
                    os.kill(number, signal.SIGALRM)
            except (ProcessLookupError, PermissionError):
                continue


@pytest.fixture
def containers(tmp_path):
    """Give a test its stand-in docker, and end what it started."""
    made = Containers(tmp_path)
    yield made
    made.end()


def wrapped(containers, name="picoquic_server", tools=("memcheck",), **kwargs):
    """Return a service whose command runs under a tool until it is stopped."""
    folder = containers.logs(name)
    program = containers.program(name, WRAPPED)
    kwargs.setdefault("post_run_cmds", [REPORT.format(logs=folder)])
    return Service(name, command(program, str(folder)), tools=tools, **kwargs)


def started(containers, service, **settings):
    """Start a wrapped service and wait until its command runs."""
    containers.start(service, **settings)
    name = service.service_name
    containers.until(
        lambda: (containers.logs(name) / "started").exists(),
        f"{name}'s start",
        name,
    )
    return containers.processes[name]


def held(containers):
    """Return the seconds each container asked to stay up for."""
    text = containers.holds.read_text() if containers.holds.exists() else ""
    return [int(line) for line in text.split()]


# --- The start script


@needs_bash
def test_a_request_ends_the_command_and_writes_the_report(containers):
    """The report is written, and the container stays up until the run timeout."""
    service = wrapped(containers)
    process = started(containers, service)
    logs = containers.logs(service.service_name)

    process.send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the reports")

    assert (logs / "report.txt").read_text() == "ERROR SUMMARY: 3 errors\n"
    log = containers.entrypoint_log(service.service_name)
    about_the_stop = [line for line in log.splitlines() if line.startswith(STOP)]
    assert about_the_stop == [
        f"{STOP} passed on to the command",
        f"{STOP} the command ended with status 124",
        f"{STOP} service 'picoquic_server' entrypoint complete",
        f"{STOP} done",
    ]
    assert "ERROR" not in log
    assert "WARNING: Command" not in log
    assert "complete with errors" not in log
    assert process.poll() is None
    assert held(containers)[0] in range(RUN_TIMEOUT - PATIENCE, RUN_TIMEOUT + 1)
    containers.let_go.touch()
    assert process.wait(PATIENCE) == 124


@needs_bash
def test_the_output_files_stay_as_they_were_at_the_request(containers):
    """What the command says while it ends goes to the files beside them."""
    service = wrapped(containers)
    process = started(containers, service)
    runtime = containers.logs(service.service_name) / "runtime"
    before = {name: (runtime / name).read_text() for name in os.listdir(runtime)}

    process.send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the reports")

    for name in ("stdout.log", "stderr.log"):
        assert (runtime / name).read_text() == before[name]
    whole = (runtime / "stderr_to_the_end.log").read_text()
    assert whole.startswith(before["stderr.log"])
    assert "ERROR: killed: Connection refused" in whole
    assert "exited with code 7" in (runtime / "stdout_to_the_end.log").read_text()


@needs_bash
@pytest.mark.skipif(REAL_TIMEOUT is None, reason="there is no timeout command here")
def test_the_real_timeout_command_ends_the_command_as_its_limit_does(containers):
    """GNU timeout takes SIGALRM for the end of its time: status 124."""
    version = subprocess.run(
        [REAL_TIMEOUT, "--version"], capture_output=True, text=True, check=False
    )
    if "GNU coreutils" not in version.stdout:
        pytest.skip("this timeout command is not GNU's")
    containers.stand_in(
        "timeout", f'( set --; {SHOWS_ITSELF})\nexec "$REAL_TIMEOUT" "$@"\n'
    )
    service = wrapped(containers)
    process = started(containers, service)

    process.send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the reports")

    log = containers.entrypoint_log(service.service_name)
    assert f"{STOP} the command ended with status 124" in log
    assert (containers.logs(service.service_name) / "report.txt").exists()


@needs_bash
def test_a_second_request_does_not_end_the_wait_for_the_command(containers):
    """The command's own status is logged, and its report is written."""
    service = wrapped(containers)
    ending = containers.tmp_path / "ending"
    second = containers.tmp_path / "second"
    waits = (
        f'touch "{ending}"; '
        f'until [[ -e "{second}" ]]; do "$REAL_SLEEP" 0.01; done; echo'
    )
    containers.program(
        service.service_name, WRAPPED.replace("trap 'echo", f"trap '{waits}", 1)
    )
    process = started(containers, service)
    log = partial(containers.entrypoint_log, service.service_name)
    process.send_signal(signal.SIGUSR1)
    containers.until(ending.exists, "the end of the command")

    # A signal that comes before the script waits again interrupts nothing, so
    # one is sent every 0.1 s
    for _ in range(10):
        time.sleep(0.1)
        process.send_signal(signal.SIGUSR1)
    # Time enough for a wait that the signal ends to say so
    time.sleep(0.3)
    second.touch()
    containers.until(lambda: held(containers), "the wait after the reports")

    assert f"{STOP} the command ended with status 124" in log()
    assert log().count("passed on to the command") == 1
    assert (containers.logs(service.service_name) / "report.txt").exists()


@needs_bash
@pytest.mark.parametrize(
    ("program", "body"),
    [
        (
            "cp",
            '[[ "$1" == */runtime/* ]] || exec /bin/cp "$@"\n'
            'head -c 5 "$1" > "$2"\nexit 1\n',
        ),
        ("mv", '[[ "$1" == *.copy ]] || exec /bin/mv "$@"\nexit 1\n'),
    ],
    ids=["the-copy-is-cut", "the-copy-cannot-be-put-in-place"],
)
def test_a_full_disk_leaves_no_half_of_an_output_file(containers, program, body):
    """The output files are whole, and the log says that they go on growing."""
    containers.stand_in(program, body)
    service = wrapped(containers)
    process = started(containers, service)
    runtime = containers.logs(service.service_name) / "runtime"
    before = {name: (runtime / name).read_text() for name in os.listdir(runtime)}

    process.send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the reports")

    assert sorted(os.listdir(runtime)) == sorted(before)
    for name, text in before.items():
        assert (runtime / name).read_text().startswith(text)
    assert "Connection refused" in (runtime / "stderr.log").read_text()
    log = containers.entrypoint_log(service.service_name)
    for name in ("stdout.log", "stderr.log"):
        assert f"no copy of {runtime / name} could be made: it goes on" in log
    assert (containers.logs(service.service_name) / "report.txt").exists()


def set_up(service, tool, tmp_path, **settings):
    """Set a tool's own environment up for a service, as a test does."""
    environment, config = ENVIRONMENTS[tool]
    environment(
        config(**settings),
        str(tmp_path),
        "execution_environment",
        tool,
        EventManager(),
    ).setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="now",
        plugin_manager=MagicMock(),
    )


@needs_bash
@pytest.mark.parametrize("tool", TOOLS)
def test_the_timeout_command_runs_the_tool_itself(containers, tool):
    """No shell stands between them, so its end is the end of the tool.

    The wrapper is the one the tool's environment writes. gdb's has a timeout
    command of its own, which waits for gdb. gperf's sets variables for the
    program, which is then the tool.
    """
    parent = containers.tmp_path / "parent"
    timeouts = containers.tmp_path / "timeouts"
    containers.stand_in("timeout", f'echo "$$" >> "{timeouts}"\n{STAND_INS["timeout"]}')
    name = "picoquic_server"
    folder = containers.logs(name)
    # The folder is the last word of the command, under each tool and without one
    body = f'echo "$PPID" > "{parent}"\nset -- "${{@: -1}}"\n{WRAPPED}'
    program = containers.program("program", body)
    containers.stand_in("valgrind", body)
    service = Service(name, command(program, str(folder)))
    setting = {"gdb": "gdb_binary", "helgrind": "valgrind_binary"}.get(tool)
    settings = {setting: containers.program(tool, body)} if setting else {}
    set_up(service, tool, containers.tmp_path, **settings)
    # The other set-up steps look for the tool in the image and on the host
    service.run_cmd["pre_run_cmds"] = [
        write
        for added in service.run_cmd["pre_run_cmds"]
        for write in WRAPPER_WRITE.findall(added)
    ]
    assert len(service.run_cmd["pre_run_cmds"]) == 1
    service.run_cmd["post_run_cmds"] = [REPORT.format(logs=folder)]
    process = started(containers, service)

    assert "Falling back to direct" not in containers.entrypoint_log(name)
    run_by = timeouts.read_text().split()
    assert parent.read_text().split() == run_by[-1:]
    assert len(run_by) == (2 if tool == "gdb" else 1)

    process.send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the reports")
    assert (folder / "report.txt").exists(), "the tool's report was never written"


@needs_bash
def test_a_request_that_comes_first_is_passed_on_once_the_command_runs(containers):
    """The request waits for the timeout command instead of being lost."""
    containers.stand_in("setsid", '"$REAL_SLEEP" 0.3\nexec "$@"\n')
    service = wrapped(containers)
    containers.start(service)
    name = service.service_name
    containers.until(
        lambda: "Running command: " in containers.entrypoint_log(name), "the start"
    )

    containers.processes[name].send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the reports")

    assert f"{STOP} the command ended with status 124" in containers.entrypoint_log(
        name
    )


@needs_bash
def test_a_request_before_the_port_is_ready_ends_the_wait_for_it(containers):
    """No client is told that the stopped server is ready, and no error is logged."""
    looks = containers.tmp_path / "looks"
    containers.stand_in(
        "sleep", f'[[ "$1" == 0.5 ]] && echo look >> "{looks}"\n{STAND_INS["sleep"]}'
    )
    service = wrapped(containers)
    process = started(containers, service, ROLE="server")

    process.send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the reports")

    log = containers.entrypoint_log(service.service_name)
    assert f"{STOP} it came before port 4443 was ready; no ready signal written" in log
    assert f"{STOP} the command ended with status 124" in log
    assert "Server ready signal written" not in log
    assert "ERROR" not in log
    assert len(looks.read_text().split()) < 120, "the wait for the port ran on"


@needs_bash
def test_a_request_after_the_commands_own_end_changes_nothing(containers):
    """The post-run commands go on, and the container exits with its own status."""
    slow = containers.program("slow", '"$REAL_SLEEP" 0.5\n')
    ends = containers.program("ends", "exit 3\n")
    service = Service("server", command(ends), [slow], ["memcheck"])
    containers.start(service)
    process = containers.processes["server"]
    containers.until(
        lambda: "Executing post-run commands" in containers.entrypoint_log("server"),
        "the post-run commands",
        "server",
    )

    process.send_signal(signal.SIGUSR1)

    assert process.wait(PATIENCE) == 3
    log = containers.entrypoint_log("server")
    assert f"{STOP} the command had already ended" in log
    assert "entrypoint complete with errors (exit code: 3)." in log
    assert log.rstrip().endswith(f"{STOP} done")
    assert not held(containers)


def health(containers, name):
    """Return what the report's reader says of a service's logs."""
    return ServiceHealthAnalyzer().analyze_service(
        name, "iut", containers.logs(name), None, None
    )


# gdb: it writes the log its script names, as gdb does up to each of the ends
GDB = """
[[ "$1" == --version ]] && exit 0
script=$(printf '%s\\n' "$@" | sed -n 's/^--command=//p')
log=$(sed -n 's/^set logging file //p' "$script")
echo "[session]" >> "$log"
if [[ "$END" == *crash* ]]; then
  echo "Program received signal SIGSEGV, Segmentation fault." >> "$log"
fi
if [[ "$END" == crash ]]; then echo "#0  f () at a.c:1" >> "$log"; exit 139; fi
[[ "$END" == own-end ]] && exit 0
if [[ "$END" == own-end-at-the-stop ]]; then
  touch "$SERVES"
  for (( i = 0; i < 3000; i++ )); do
    [[ -e "$COPIED" ]] && break
    "$REAL_SLEEP" 0.01
  done
  exit 0
fi
trap 'exit 1' TERM
touch "$SERVES"
for (( i = 0; i < 3000; i++ )); do "$REAL_SLEEP" 0.01; done
"""
NO_TRACE = "No stack trace found"


@needs_bash
@pytest.mark.parametrize(
    ("end", "status", "trace"),
    [
        (
            "stop",
            124,
            f"{NO_TRACE}: PANTHER stopped the program;"
            " by then gdb had recorded no crash signal",
        ),
        (
            "crash-then-stop",
            124,
            f"{NO_TRACE}: PANTHER stopped the program;"
            " by then gdb had recorded SIGSEGV, but no stack trace",
        ),
        (
            "limit",
            124,
            f"{NO_TRACE}: the run timeout ended the program;"
            " by then gdb had recorded no crash signal",
        ),
        (
            "gdb-limit",
            124,
            f"{NO_TRACE}: gdb's time limit (execution_timeout) ended the program;"
            " by then gdb had recorded no crash signal",
        ),
        ("crash", 139, "#0  f () at a.c:1"),
        ("own-end", 0, NO_TRACE),
        ("own-end-at-the-stop", 0, NO_TRACE),
    ],
    ids=[
        "stop",
        "crash-then-stop",
        "limit",
        "gdb-limit",
        "crash",
        "own-end",
        "own-end-at-the-stop",
    ],
)
def test_gdbs_trace_file_says_how_the_program_ended(containers, end, status, trace):
    """The status is the one of before; only the trace file says more."""
    name = "picoquic_server"
    limit = 1 if end == "limit" else RUN_TIMEOUT
    service = Service(name, command("/bin/echo", timeout=limit))
    set_up(
        service,
        "gdb",
        containers.tmp_path,
        gdb_binary=containers.program("gdb", GDB),
        execution_timeout=1 if end == "gdb-limit" else 0,
        # The set-up would lift this process's own core limit
        enable_core_dumps=False,
    )
    if end.endswith("limit"):
        # The longer limit, around gdb's own, does not end first
        containers.stand_in(
            "timeout",
            'seconds=$1\nshift\n[[ "$seconds" == 1 ]] || exec "$@"\n'
            '"$@" &\n"$REAL_SLEEP" 1.2\nkill -TERM $!\nwait $!\nexit 124\n',
        )
    serves, copied = (containers.tmp_path / each for each in ("serves", "copied"))
    if end == "own-end-at-the-stop":
        # The copy of the output lasts until the program has ended
        containers.stand_in(
            "cp",
            '[[ "$1" == */stderr.log ]] || exec /bin/cp "$@"\n'
            '/bin/cp "$@"\ntouch "$COPIED"\n'
            'shown=("$PROC"/*)\n'
            "for (( i = 0; i < 3000; i++ )); do\n"
            '  kill -0 "${shown##*/}" 2>/dev/null || break\n'
            '  "$REAL_SLEEP" 0.01\n'
            "done\n",
        )
    containers.start(service, END=end, SERVES=str(serves), COPIED=str(copied))
    process = containers.processes[name]
    if end.endswith("stop"):
        containers.until(serves.exists, "gdb's start")
        process.send_signal(signal.SIGUSR1)
        containers.until(lambda: held(containers), "the wait after the reports")
        containers.let_go.touch()

    assert process.wait(PATIENCE) == status
    (written,) = containers.logs(name).glob("*.trace")
    assert written.read_text() == f"{trace}\n"
    found = health(containers, name)
    assert found.crashed is (end == "crash")


@needs_bash
@pytest.mark.parametrize(
    "shown",
    [("timeout", "0000000000000000"), ("picoquicdemo", "0000000000002000")],
    ids=["a-timeout-that-does-not-catch-it", "the-program-in-its-place"],
)
def test_a_timeout_command_that_cannot_be_asked_is_left_alone(containers, shown):
    """No signal reaches a program that would die of it; the script says so."""
    name, caught = shown
    containers.stand_in(
        "timeout", f'shift\n( set -- {name} {caught}; {SHOWS_ITSELF})\nexec "$@"\n'
    )
    service = wrapped(containers)
    process = started(containers, service)

    process.send_signal(signal.SIGUSR1)
    containers.until(
        lambda: f"{STOP} not passed on" in containers.entrypoint_log("picoquic_server"),
        "the answer",
    )

    assert process.poll() is None
    runtime = containers.logs("picoquic_server") / "runtime"
    assert sorted(os.listdir(runtime)) == sorted(
        entry for entry in os.listdir(runtime) if "to_the_end" not in entry
    )
    assert "Connection refused" not in (runtime / "stderr.log").read_text()


@needs_bash
def test_a_tool_that_is_not_in_the_image_is_named(containers, clock):
    """The command runs to its own end, and PANTHER says why there is no report.

    The log is read once the script has ended: nothing can come after it. At the
    teardown PANTHER asks the service although its log says that the tool is missing.
    """
    service = wrapped(containers, tools=(), post_run_cmds=[])
    let_end = containers.tmp_path / "let_end"
    serves = "for (( i = 0; i < 3000; i++ )); do"
    containers.program(
        service.service_name,
        WRAPPED.replace(serves, f'{serves} [[ -e "{let_end}" ]] && exit 0;', 1),
    )
    service.run_under("memcheck", "valgrind-of-another-image --tool=memcheck")
    process = started(containers, service)
    process.send_signal(signal.SIGUSR1)
    log = partial(containers.entrypoint_log, service.service_name)
    containers.until(lambda: f"{STOP} no report" in log(), "the answer")
    assert process.poll() is None
    let_end.touch()
    assert process.wait(PATIENCE) == 0
    answer, *rest = [text for text in log().splitlines() if text.startswith(STOP)]
    assert "'valgrind-of-another-image'" in answer
    assert rest == [f"{STOP} done"]
    runtime = containers.logs(service.service_name) / "runtime"
    assert "Connection refused" not in (runtime / "stderr.log").read_text()
    assert not list(runtime.glob("*_to_the_end.log"))

    waiting = Waiting(containers.tmp_path / "waiting", "server")
    (fallback,) = [text for text in log().splitlines() if "Falling back" in text]
    waiting.say("server", "Current working directory: /", fallback)
    waiting.say("server", "Running command: x")
    clock.at = {1: lambda: waiting.say("server", answer)}
    waiting.ask()
    assert clock.now < 1.5
    (said,) = waiting.warnings()
    assert "The tool of server wrote no report: it is not in the image" in said
    assert "server_entrypoint.log" in said


@needs_bash
def test_a_failing_post_run_command_answers_and_keeps_the_container_up(containers):
    """A critical post-run command that fails ends the script, not the container."""
    service = wrapped(containers, post_run_cmds=["false && true", "echo not reached"])
    process = started(containers, service)

    process.send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the failure")

    log = containers.entrypoint_log("picoquic_server")
    assert log.rstrip().endswith(f"{STOP} done")
    assert "entrypoint complete" not in log
    assert process.poll() is None


@needs_bash
def test_the_second_wait_is_for_the_command_not_for_a_background_job(containers):
    """A job that a phase left in the background does not end the wait."""
    service = wrapped(containers)
    script = containers.script(service)
    containers.script = lambda _service: script
    text = script.read_text()
    launch = '  setsid bash -c "$WRAPPED_CMD"'
    assert text.count(launch) == 1
    script.write_text(text.replace(launch, f'  "$REAL_SLEEP" 0.1 &\n{launch}'))
    process = started(containers, service)

    process.send_signal(signal.SIGUSR1)
    containers.until(lambda: held(containers), "the wait after the reports")

    log = containers.entrypoint_log("picoquic_server")
    assert f"{STOP} the command ended with status 124" in log


@needs_bash
@pytest.mark.parametrize("tools", [(), ("strace",), ("gperf_cpu",)])
def test_other_services_keep_their_start_script(containers, tools):
    """Without one of the four tools the script knows no request."""
    script = containers.script(wrapped(containers, tools=tools)).read_text()
    assert "USR1" not in script
    assert "stop request" not in script
    assert "\ntrap " not in script


@needs_bash
@pytest.mark.parametrize("tool", TOOLS)
def test_a_service_under_each_of_the_four_tools_can_be_asked(containers, tool):
    """The wrapper each tool writes puts the trap in the start script."""
    script = containers.script(wrapped(containers, tools=(tool,))).read_text()
    can_be_asked = "trap on_stop_request USR1" in script
    assert can_be_asked


@needs_bash
@pytest.mark.parametrize(
    ("tools", "asked"),
    [
        (("strace", "memcheck"), True),
        (("memcheck", "gdb"), True),
        (("memcheck", "strace"), False),
        (("gperf_heap", "iterations"), False),
        # One iteration needs no wrapper, so the profiler still runs
        (("gperf_heap", "one iteration"), True),
    ],
)
def test_only_a_tool_whose_wrapper_runs_is_asked_for_its_reports(
    containers, clock, tools, asked
):
    """The last wrapping environment runs; the ones before it report nothing."""
    waiting = Waiting(containers.tmp_path / "waiting", "server")
    service = Service("server", command("x"))
    for tool in tools:
        settings = {}
        if "iteration" in tool:
            settings["iterations"] = 1 if tool == "one iteration" else 2
            tool = "iterations"
        set_up(service, tool, containers.tmp_path, **settings)
    can_be_asked = "trap on_stop_request USR1" in containers.script(service).read_text()
    assert can_be_asked is asked
    waiting.go_by_the_scripts_of(containers)
    waiting.ask()
    assert ("kill" in waiting.docker.commands) is asked


# --- When the command is asked, and what the grades then say


class CollectingTester(Service, ITesterManager):
    """A tester that the real Ivy grader grades."""

    grader = None

    def is_tester(self):
        """Tell that the service is a tester."""
        return True

    def _do_run_tests(self):
        """Run nothing."""

    def get_test_results(self):
        """Return nothing."""

    def set_collected_outputs(self, outputs):
        """Keep what the first collection found."""
        self.collected_outputs = outputs

    def analyze_outputs(self):
        """Grade the outputs."""
        grader = self.grader(self.service_name, self.test_case)
        return grader.analyze_outputs_with_data(self.collected_outputs)


TESTER_ENDS = 'echo "> quic_packet"\necho test_completed\n'
# Sees the server's end, then fails its test and exits with a failure
TESTER_RUNS = """
echo "> quic_packet"
echo ready > "$1/started"
for (( i = 0; i < 3000; i++ )); do
  if [[ -e "$2/tool.log" ]]; then
    echo 'assertion_failed("quic.ivy: line 3")'; exit 1
  fi
  "$REAL_SLEEP" 0.01
done
"""
# Another implementation, without a tool, which does the same
PEER_RUNS = """
echo serving
echo ready > "$1/started"
for (( i = 0; i < 3000; i++ )); do
  if [[ -e "$2/tool.log" ]]; then echo "ERROR: Connection refused" >&2; exit 9; fi
  "$REAL_SLEEP" 0.01
done
"""


#: Such an implementation again, under a gdb that its image does not have
WITHOUT_ITS_TOOL = ("gdb", "missing")


@pytest.fixture
def grader(monkeypatch):
    """Give the testers the real Ivy grader."""
    if not IVY_GRADER.is_file():
        pytest.skip("the Ivy tester's submodule is not checked out")
    from panther.plugins.services.testers.panther_ivy.ivy_analysis_mixin import (
        IvyAnalysisMixin,
    )

    class Grader(IvyAnalysisMixin):
        def __init__(self, service_name, test_case):
            self.service_name = service_name
            self.test_case = test_case
            self.logger = logging.getLogger("ivy-grader")

    monkeypatch.setattr(CollectingTester, "grader", Grader)


def run_a_test(containers, tester, peers, tools):
    """Run one test to its teardown and return what its reports say.

    Args:
        containers: The stand-in docker.
        tester: The tester's program, or None for a test without a tester.
        peers: The names of the other implementations, each with its tools.
        tools: The tools of the server, whose end the others see.

    Returns:
        The grades, what each part of the test left at its first collection, and
        the order of the events that matter.
    """
    server = wrapped(containers, tools=tools)
    server_logs = str(containers.logs(server.service_name))
    services = [server]
    for name, peer_tools in peers.items():
        if peer_tools and peer_tools != WITHOUT_ITS_TOOL:
            services.append(wrapped(containers, name, peer_tools))
        else:
            program = containers.program(name, PEER_RUNS)
            args = f"{containers.logs(name)} {server_logs}"
            services.append(Service(name, command(program, args)))
            if peer_tools:
                services[-1].run_under("gdb", "gdb-of-another-image")
    if tester is not None:
        args = f"{containers.logs('ivy_client')} {server_logs}"
        program = containers.program("ivy_client", tester)
        services.append(CollectingTester("ivy_client", command(program, args)))
    containers.set_services(*services)
    for service in services:
        if tester == TESTER_ENDS and service.is_tester():
            containers.start(service)
            assert containers.processes["ivy_client"].wait(PATIENCE) == 0
        else:
            started(containers, service)

    environment = containers.environment
    environment.test_config = SimpleNamespace(continue_on_failure=False)
    monitor = BackgroundServiceMonitor(
        environment,
        [service.service_name for service in services],
        SimpleNamespace(monitoring_interval_seconds=1, failure_threshold_count=1),
        testers=[s.service_name for s in services if s.is_tester()],
    )
    monitor.monitoring_active = True
    environment.background_monitor = containers.monitor = monitor

    case = SimpleNamespace(
        logger=logging.getLogger("reporting-tool-test"),
        environment_plugin_manager=[environment],
        test_experiment_dir=containers.test_dir,
        test_name="test",
        emitter_registry=SimpleNamespace(
            environment_emitter=EnvironmentEventEmitter(EventManager()),
            service_emitter=None,
        ),
        service_managers=services,
    )
    for service in services:
        # As in a run: the grader opens a file only below the test's folder
        service.test_case = case
    analyzer = OutputAnalyzer(case)
    results = analyzer.run_tester_analysis(analyzer.collect_outputs())
    health = analyzer.run_service_health_analysis()
    states = {
        service.service_name: (
            service.container_status,
            service.container_exit_code,
            service.container_restart_count,
        )
        for service in services
    }
    written_at_the_grades = (
        containers.logs(server.service_name) / "report.txt"
    ).exists()
    environment.teardown_environment()
    monitor_says = monitor._get_termination_details()
    grade = {name: result["results"] for name, result in results.items()}
    for result in grade.values():
        # The rows hold the times and the paths of this run
        result.pop("detailed_results")
    return SimpleNamespace(
        grades={
            "verdict": grade,
            "health": {
                # The logs' size alone grows by the lines of the stop
                item.service_name: {**vars(item), "log_size_bytes": None}
                | {"status": item.status}
                for item in health
            },
            "states": states,
            "stopped": {
                service.service_name: service.container_stop_details()
                for service in services
            },
            "failed_services": monitor_says["failed_services"],
            "ended_early": environment.should_terminate_early(),
        },
        reported_at_the_grades=written_at_the_grades,
        reported=(containers.logs(server.service_name) / "report.txt").exists(),
        asked=[words for words in containers.commands if words[0] == "kill"],
    )


CASES = [
    pytest.param(TESTER_ENDS, {}, True, id="the-tester-has-ended"),
    pytest.param(
        TESTER_ENDS, {"second_server": ("gdb",)}, True, id="two-services-are-asked"
    ),
    pytest.param(TESTER_RUNS, {}, False, id="the-tester-still-runs"),
    pytest.param(
        TESTER_ENDS, {"second_server": ()}, False, id="another-command-still-runs"
    ),
    pytest.param(
        TESTER_ENDS,
        {"second_server": WITHOUT_ITS_TOOL},
        False,
        id="another-tool-is-not-in-its-image",
    ),
    pytest.param(None, {}, False, id="there-is-no-tester"),
    pytest.param(
        None, {"second_server": ()}, False, id="no-tester-and-another-command"
    ),
]


@needs_bash
@pytest.mark.parametrize(("tester", "peers", "before_the_grades"), CASES)
def test_the_grades_are_those_of_a_test_in_which_nothing_is_stopped(
    tmp_path, grader, tester, peers, before_the_grades
):
    """The reports come, and no grade, state or exit code changes for them."""
    outcomes = []
    for tools in (("strace",), ("memcheck",)):
        is_asked = tools == ("memcheck",)
        folder = tmp_path / ("asked" if is_asked else "not-asked")
        folder.mkdir()
        containers = Containers(folder)
        unasked = {(): (), WITHOUT_ITS_TOOL: ()}
        given = {
            name: under if is_asked else unasked.get(under, ("strace",))
            for name, under in peers.items()
        }
        try:
            outcomes.append(run_a_test(containers, tester, given, tools))
        finally:
            containers.end()

    plain, asked = outcomes
    assert not plain.asked
    assert not plain.reported
    assert asked.reported, "the tool's report was never written"
    assert len(asked.asked) == 1
    assert asked.reported_at_the_grades is before_the_grades
    assert asked.grades == plain.grades
    if tester == TESTER_ENDS:
        assert asked.grades["verdict"]["ivy_client"]["passed"], "nothing was graded"
    assert asked.grades["failed_services"] == []


# --- The wait itself, on a stand-in clock


class Clock:
    """The time of the output manager; a pause moves it on and runs a hook."""

    def __init__(self):
        """Start at zero."""
        self.now = 0.0
        self.at = {}

    def monotonic(self):
        """Return the time."""
        return self.now

    def sleep(self, seconds):
        """Move the time on, and do what is due."""
        self.now += seconds
        assert self.now < 1000, "the wait does not end"
        for due in [due for due in self.at if due <= self.now]:
            self.at.pop(due)()


class Docker:
    """Docker's answers about containers that are only names."""

    def __init__(self, *names):
        """Let every container run."""
        self.clock = None
        self.running = dict.fromkeys(names, True)
        self.commands = []
        #: By command, the time at which its limit ends it
        self.limits = []
        #: By verb, the error it raises or the answer it gives
        self.errors = {}
        #: By verb, the seconds a command takes
        self.takes = {}
        self.test_interrupted = False

    def execute_docker_command(self, docker_args, timeout=300, check=True, **_kwargs):
        """Answer a command, or raise what is set for its verb."""
        assert check is False
        verb, name = docker_args[0], docker_args[-1]
        self.commands.append(verb)
        if self.clock is not None:
            self.limits.append(self.clock.now + timeout)
            taken = self.takes.get(verb, 0)
            self.clock.now += min(taken, timeout)
            if taken > timeout:
                raise subprocess.TimeoutExpired("docker", timeout)
        error = self.errors.get(verb)
        if isinstance(error, Exception):
            raise error
        if error is not None:
            return error
        if verb == "kill":
            taken = [each for each in docker_args[2:] if self.running.get(each)]
            return SimpleNamespace(
                stdout="\n".join(taken), stderr="", returncode=int(not taken)
            )
        if name not in self.running:
            said = f"Error response from daemon: No such container: {name}"
            return SimpleNamespace(stdout="", stderr=said, returncode=1)
        return SimpleNamespace(
            stdout=str(self.running[name]).lower(), stderr="", returncode=0
        )


@pytest.fixture
def clock(monkeypatch):
    """Replace the output manager's clock."""
    made = Clock()
    monkeypatch.setattr(output_module, "time", made)
    return made


class Waiting:
    """An output manager at a test's teardown, with services that are asked."""

    def __init__(self, tmp_path, *names):
        """Log that each service's command runs."""
        self.docker = Docker(*names)
        self.services = [
            Service(name, command("x"), tools=("memcheck",)) for name in names
        ]
        self.folder = tmp_path
        for name in names:
            (tmp_path / "logs" / name).mkdir(parents=True)
            self.say(name, "Current working directory: /", "Running command: x")
        # A logger of its own: PANTHER's settings of the others do not reach it
        logger = logging.Logger("waiting-test")
        self.records = []
        handler = logging.Handler()
        handler.emit = self.records.append
        logger.addHandler(handler)
        self.manager = DockerComposeOutputManager(
            tmp_path,
            logger,
            docker_executor=self.docker,
            output_collector=SimpleNamespace(),
        )
        self.manager.test_is_over = True
        self.manager.stops_on_request = dict.fromkeys(names, True)

    def go_by_the_scripts_of(self, containers):
        """Take the note that the environment made when it wrote the scripts."""
        noted = containers.environment.output_manager.stops_on_request
        self.manager.stops_on_request = noted

    def say(self, name, *lines):
        """Add lines to a start script's log."""
        with open(self.folder / "logs" / name / f"{name}_entrypoint.log", "a") as log:
            log.writelines(f"[2026-01-01 00:00:00] {line}\n" for line in lines)

    def ask(self):
        """Ask for the reports."""
        self.manager._have_reports_written(self.services)

    def warnings(self):
        """Return the texts of the WARNINGs and worse."""
        return [
            record.getMessage()
            for record in self.records
            if record.levelno >= logging.WARNING
        ]


def test_the_wait_ends_with_the_last_answer(tmp_path, clock):
    """Two services share one wait, which ends once both have answered."""
    waiting = Waiting(tmp_path, "server", "client")
    clock.at = {
        3: lambda: waiting.say("server", f"{STOP} done"),
        5: lambda: waiting.say("client", f"{STOP} done"),
    }
    waiting.ask()
    assert 5 <= clock.now < 5.5
    assert waiting.docker.commands.count("kill") == 1
    assert not waiting.warnings()


def test_a_command_that_ignores_the_request_costs_thirty_seconds(tmp_path, clock):
    """The wait ends 30 seconds after it began, for all services together."""
    waiting = Waiting(tmp_path, "server", "client")
    waiting.ask()
    assert clock.now == pytest.approx(30)
    said = waiting.warnings()
    assert [("server" in text, "client" in text) for text in said] == [
        (True, False),
        (False, True),
    ]
    assert not any("timed out" in text or "timeout" in text for text in said)
    waiting.ask()
    assert clock.now == pytest.approx(30)
    assert waiting.docker.commands.count("kill") == 1
    assert waiting.warnings() == said


@pytest.mark.parametrize("gone", [True, False], ids=["removed", "exited"])
def test_a_container_that_ends_ends_its_wait(tmp_path, clock, gone):
    """The wait looks at the container too, and says that it ended."""
    waiting = Waiting(tmp_path, "server")

    def end():
        waiting.docker.running["server"] = False
        if gone:
            waiting.docker.running.clear()

    clock.at = {3: end}
    waiting.ask()
    assert clock.now < 6
    assert len(waiting.warnings()) == 1
    assert "its container has ended" in waiting.warnings()[0]


def test_a_refusal_of_the_start_script_ends_the_wait(tmp_path, clock):
    """PANTHER goes on at once when the command cannot be ended."""
    waiting = Waiting(tmp_path, "server")
    clock.at = {1: lambda: waiting.say("server", f"{STOP} not passed on: no timeout")}
    waiting.ask()
    assert clock.now < 1.5
    assert "could not end the command" in waiting.warnings()[0]


def test_an_answer_older_than_the_request_does_not_count(tmp_path, clock):
    """A log that a run before left in the folder answers nothing."""
    waiting = Waiting(tmp_path, "server")
    waiting.say("server", f"{STOP} done", "Current working directory: /")
    waiting.say("server", "Running command: x")
    waiting.ask()
    assert clock.now == pytest.approx(30)
    assert len(waiting.warnings()) == 1


#: What the docker command says while the daemon is away
NO_DAEMON = SimpleNamespace(
    stdout="",
    stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock.",
    returncode=1,
)


@pytest.mark.parametrize(
    "error",
    [subprocess.TimeoutExpired("docker", 1), OSError("no docker"), NO_DAEMON],
    ids=["no-answer", "not-started", "an-error"],
)
@pytest.mark.parametrize("verb", ["inspect", "kill"])
def test_a_docker_that_fails_does_not_stop_the_collection(tmp_path, clock, verb, error):
    """The service is named in a WARNING, and nothing is waited for."""
    waiting = Waiting(tmp_path, "server")
    waiting.docker.errors[verb] = error
    waiting.ask()
    assert clock.now == 0
    said = waiting.warnings()
    if error is not NO_DAEMON:
        assert any(f"docker {verb} gave no answer" in text for text in said)
    lost = [text for text in said if "may be missing or cut" in text]
    assert len(lost) == 1
    assert "the tool of server " in lost[0]
    assert not any("timed out" in text for text in said)


def test_a_docker_that_fails_before_the_grades_is_asked_again(tmp_path, clock):
    """Nothing is lost yet: the teardown asks for the reports."""
    waiting = Waiting(tmp_path, "server")
    waiting.manager.test_is_over = False
    waiting.docker.errors["inspect"] = NO_DAEMON
    waiting.ask()
    assert not waiting.warnings()
    waiting.docker.errors.clear()
    waiting.manager.test_is_over = True
    waiting.docker.takes["kill"] = 0.5
    clock.at = {1: lambda: waiting.say("server", f"{STOP} done")}
    waiting.ask()
    assert waiting.docker.commands.count("kill") == 1
    assert not waiting.warnings()


def test_a_docker_that_hangs_costs_a_test_thirty_seconds_in_all(tmp_path, clock):
    """The teardown has what the collection before the grades left."""
    waiting = Waiting(tmp_path, "server", "client")
    waiting.docker.clock = clock
    waiting.docker.takes["inspect"] = 20
    waiting.manager.test_is_over = False
    waiting.docker.running.clear()
    waiting.services = waiting.services[:1]
    waiting.ask()
    assert clock.now == pytest.approx(20)
    waiting.docker.takes["inspect"] = 600
    waiting.manager.test_is_over = True
    waiting.ask()
    assert clock.now == pytest.approx(30)
    assert "may be missing" in waiting.warnings()[-1]


def test_a_service_that_ran_at_the_request_is_read_as_running_to_the_end(
    tmp_path, clock
):
    """The teardown reads the end of a stopped service's peer as no failure."""
    waiting = Waiting(tmp_path, "server", "client")
    waiting.manager.output_collector = MagicMock(output_files={})
    ended = {"Status": "exited", "ExitCode": 9}
    answer = waiting.docker.execute_docker_command

    def execute(docker_args, **kwargs):
        if docker_args[0] == "inspect" and "--format" not in docker_args:
            state = json.dumps([{"State": ended, "RestartCount": 0}])
            return SimpleNamespace(stdout=state, stderr="", returncode=0)
        if docker_args[0] in ("inspect", "kill"):
            return answer(docker_args, **kwargs)
        said = "server\nclient\n" if docker_args[0] == "ps" else ""
        return SimpleNamespace(stdout=said, stderr="", returncode=0)

    waiting.docker.execute_docker_command = execute
    clock.at = {
        1: lambda: waiting.say("server", f"{STOP} done"),
        2: lambda: waiting.say("client", f"{STOP} not passed on: no timeout"),
    }
    for _ in range(2):
        waiting.manager.perform_final_output_registration(waiting.services)
        assert [
            (service.container_status, service.container_exit_code)
            for service in waiting.services
        ] == [("running", None)] * 2
    assert waiting.docker.commands.count("kill") == 1


def test_docker_gets_no_longer_than_the_wait_has_left(tmp_path, clock):
    """A docker that hangs cannot make the wait longer than its limit."""
    waiting = Waiting(tmp_path, "server")
    waiting.docker.clock = clock
    # The looks at the container come every two seconds after the request: the
    # last one has less than a second left
    waiting.docker.takes["kill"] = 1.3
    clock.at = {29: lambda: waiting.docker.takes.update(inspect=60)}
    waiting.ask()
    assert waiting.docker.commands[-1] == "inspect"
    assert max(waiting.docker.limits) <= 30 + 1e-6
    assert clock.now == pytest.approx(30)


@pytest.mark.parametrize(
    "state", ["ended", "gone", "compiling", "complete", "interrupted"]
)
def test_a_service_with_nothing_to_stop_is_not_asked(tmp_path, clock, state):
    """No request and no wait where no command runs, or the user stopped the test."""
    waiting = Waiting(tmp_path, "server")
    if state == "ended":
        waiting.docker.running["server"] = False
    elif state == "gone":
        waiting.docker.running.clear()
    elif state == "compiling":
        waiting.say("server", "Current working directory: /", "Executing compile")
    elif state == "complete":
        waiting.say("server", "Service 'server' entrypoint complete with errors")
    else:
        waiting.docker.test_interrupted = True
    waiting.ask()
    assert "kill" not in waiting.docker.commands
    assert clock.now == 0
    assert not waiting.warnings()


def test_a_start_script_that_has_logged_nothing_is_not_called_unreadable(
    tmp_path, clock
):
    """A container that has just started has an empty log."""
    waiting = Waiting(tmp_path, "server")
    (tmp_path / "logs" / "server" / "server_entrypoint.log").write_text("")
    waiting.ask()
    (said,) = waiting.warnings()
    assert "has logged nothing yet, or its log cannot be read" in said


def test_a_link_in_place_of_the_log_is_not_read(tmp_path, clock):
    """The container can write in the folder, so a link there is not followed."""
    waiting = Waiting(tmp_path, "server")
    log = tmp_path / "logs" / "server" / "server_entrypoint.log"
    log.rename(tmp_path / "elsewhere.log")
    log.symlink_to(tmp_path / "elsewhere.log")
    assert waiting.manager._entrypoint_log("server") == ""
    waiting.ask()
    assert "kill" not in waiting.docker.commands
    (said,) = waiting.warnings()
    assert "the tool of server may be missing" in said
    log.unlink()
    os.mkfifo(log)
    assert waiting.manager._entrypoint_log("server") == ""


def test_tests_without_such_a_tool_ask_docker_nothing(containers, clock):
    """Their collection makes the docker calls it always made."""
    waiting = Waiting(containers.tmp_path / "waiting", "server")
    waiting.services = [
        Service("server", command("x"), tools=("strace",)),
        Service("client", command("x"), tools=("gperf_cpu",)),
        Service("third", command("x")),
    ]
    for service in waiting.services:
        containers.script(service)
    waiting.go_by_the_scripts_of(containers)
    assert sorted(waiting.manager.stops_on_request) == ["client", "server", "third"]
    waiting.ask()
    assert waiting.docker.commands == []

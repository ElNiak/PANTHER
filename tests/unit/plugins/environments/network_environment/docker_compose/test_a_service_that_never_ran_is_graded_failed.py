"""The health analysis fails a Docker Compose service that never ran or failed.

A service whose run command the entrypoint never started (its program is
missing, an address did not resolve, there is nothing to run, a folder is
missing, a setup command failed or ended the entrypoint, or the outputs were read
before it) is graded failed, and so is one whose command the shell could not find
or execute. The error summary gives the reason; the Markdown and JSON reports and
the web page show it. A service that Docker restarted is graded degraded, with
the number of restarts, or failed when the container's last exit code, read while
it is not up, is an error's. A program that ran is graded by its own exit code: 0 and
124, a time limit's, are normal ends, and any other code fails the service. A
program that still runs when the outputs are read has no code, and neither has one
that PANTHER is about to stop.

Each test renders the entrypoint from the real template and runs the whole
script in the host's bash, once per start of the container: /app moves under
the test's directory, and stand-ins replace the commands the host may lack or
that would reach the network. The output manager then reads the container's state
from a stand-in docker, the analysis grades the service, and the status
collector reads the grade as the reports do. No container starts.
"""

import json
import logging
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from panther.core.observer.management.event_manager import EventManager
from panther.core.reporting.status_collector import StatusCollector
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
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
from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (  # noqa: E501
    DockerComposeOutputManager,
)
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.services.service_event_mixin import ServiceManagerEventMixin
from panther.plugins.services.services_interface import IServiceManager

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="the entrypoint runs in bash")

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
SERVICE = "picoquic_client"
TEST_NAME = "0_handshake"
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

STAND_INS = {
    "hostname": "echo 10.0.0.9\n",
    "getent": "exit 2\n",
    "nslookup": "exit 1\n",
    "ping": "exit 1\n",
    "setsid": 'exec "$@"\n',
    # GNU ldd reads a bare name from the working directory, not from PATH. A
    # program it accepts leaves the shell's trace on its standard error.
    "ldd": (
        'echo "+ ldd $1" >&2\n'
        'case "$1" in */*) ;; *) set -- "./$1" ;; esac\n'
        '[ -f "$1" ] || { echo "ldd: $1: No such file or directory" >&2; exit 1; }\n'
    ),
    "leave": 'exit "$1"\n',
    "die": 'kill -"$1" $$\n',
    # Its limit, a second in these tests, always runs out
    "timeout": "sleep 1.1\nexit 124\n",
    # Runs what follows its options, as strace does; the check asks its version
    "strace": (
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = -- ]; then shift; exec "$@"; fi\n'
        "  shift\n"
        "done\n"
    ),
}

MISSING_PROGRAM = "/nonexistent/server"
LDD_ERROR = f"ldd command failed: ldd: {MISSING_PROGRAM}: No such file or directory"
UNRESOLVED = (
    "Could not resolve the decimal or hex address of ghost_server; "
    "the run command is not run"
)
NOT_STARTED = "The run command had not started when the outputs were read"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


class Service(ServiceManagerEventMixin, IServiceManager):
    """A service manager with the members the render and the grade read."""

    def __init__(self, phases):
        """Set the phases, all empty but the ones given."""
        IPlugin.__init__(self)
        self.service_name = SERVICE
        self.implementation_name = "picoquic"
        self.environments = {}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [],
            "post_run_cmds": [],
            **phases,
        }

    def is_tester(self):
        """Tell that the service is an implementation under test."""
        return False

    def get_output_patterns(self):
        """Return no output pattern."""
        return []


class InspectedDocker:
    """Answer the output manager's docker commands for one container."""

    def __init__(self, status, exit_code, restart_count):
        """Keep the state ``docker inspect`` prints."""
        state = {"Status": status, "ExitCode": exit_code}
        self.inspect = json.dumps([{"State": state, "RestartCount": restart_count}])

    def execute_docker_command(self, docker_args, **_options):
        """Return the answer to the docker subcommand in ``docker_args``."""
        answers = {"ps": f"{SERVICE}\n", "inspect": self.inspect}
        stdout = answers.get(docker_args[0], "")
        return SimpleNamespace(stdout=stdout, returncode=0 if stdout else 1)


def run_command(binary, args="", working_dir=""):
    """Return a run command in the shape a service manager gives."""
    return {
        "working_dir": working_dir,
        "command_binary": binary,
        "command_args": args,
        "timeout": None,
        "environment": {},
    }


class Container:
    """A container of the service, whose entrypoint runs in the host's bash."""

    def __init__(self, tmp_path, phases):
        """Render the entrypoint of a service with these phases."""
        self.tmp_path = tmp_path
        self.service = Service(phases)
        self.test_dir = tmp_path / "experiment" / TEST_NAME
        self.logs = self.test_dir / "logs" / SERVICE
        self.logs.mkdir(parents=True)
        self.entrypoint_log = self.logs / f"{SERVICE}_entrypoint.log"
        self.bin_dir = tmp_path / "bin"
        self.bin_dir.mkdir()
        for name, body in STAND_INS.items():
            stand_in = self.bin_dir / name
            stand_in.write_text("#!/bin/bash\n" + body)
            stand_in.chmod(0o755)

        render = tmp_path / "render"
        render.mkdir()
        events = EventManager()
        env = DockerComposeEnvironment(
            env_config_to_test=DockerComposeConfig(),
            output_dir=str(render),
            env_type="network_environment",
            env_sub_type="docker_compose",
            event_manager=events,
        )
        env.services_managers = [self.service]
        env.initialize(None, render, events, None)
        rendered = render / f"entrypoint_{SERVICE}.sh"
        env.generate_entrypoint_with_structured_args(
            self.service,
            {"output_dir": str(render), "log_dir": str(render / "logs")},
            "run_timestamp",
            rendered,
            render / "entrypoint_template.sh",
        )
        self.script = tmp_path / "entrypoint.sh"
        self.script.write_text(
            rendered.read_text()
            .replace("/app/logs", str(self.logs))
            .replace("/app", str(tmp_path / "container"))
        )

    def start(self):
        """Run the entrypoint to its end and return its exit code."""
        return subprocess.run(
            [BASH, str(self.script)],
            capture_output=True,
            text=True,
            cwd=self.tmp_path,
            env={
                "PATH": os.pathsep.join([str(self.bin_dir), *SYSTEM_PATH]),
                "HOME": str(self.tmp_path / "home"),
            },
            timeout=60,
            check=False,
        ).returncode

    def rewind_log_to(self, message):
        """Cut the entrypoint's log before the last line that holds a message."""
        text = self.entrypoint_log.read_text()
        assert message in text
        kept = text[: text.rindex(message)]
        self.entrypoint_log.write_text(kept[: kept.rindex("\n") + 1])

    def graded(self, status, exit_code, restart_count=0):
        """Return the service's grade once its outputs are collected.

        Args:
            status: The ``State.Status`` that docker inspect prints.
            exit_code: The ``State.ExitCode`` it prints.
            restart_count: The ``RestartCount`` it prints.

        Returns:
            The status, exit code and error summary the reports read, and
            whether the runtime phase counts as completed. The whole record the
            reports read stays in ``health``.
        """
        DockerComposeOutputManager(
            self.test_dir,
            docker_executor=InspectedDocker(status, exit_code, restart_count),
        ).copy_container_outputs_to_host([self.service])
        environment = SimpleNamespace(
            services_managers=[self.service],
            _get_service_log_directory=lambda name: self.test_dir / "logs" / name,
        )
        OutputAnalyzer(
            SimpleNamespace(
                logger=logging.getLogger("never-ran-test"),
                environment_plugin_manager=[environment],
                test_experiment_dir=self.test_dir,
            )
        ).run_service_health_analysis()
        summary = StatusCollector(self.test_dir.parent).collect_experiment_summary()
        (health,) = summary.services
        self.health = health
        return (
            health.status,
            health.exit_code,
            health.error_summary,
            health.phases_completed["runtime"],
        )


def leaves(status):
    """Return the run command of a program that exits with a status."""
    return run_command("/bin/bash", f"-c 'exit {status}'")


def times_out():
    """Return the run command of a program that its time limit ends."""
    return {**leaves(0), "timeout": 1}


def dies_by(signal):
    """Return the run command of a program that a signal ends."""
    return run_command("/bin/bash", f"-c 'die {signal}'")


@pytest.mark.parametrize(
    ("phases", "exit_code", "reason"),
    [
        pytest.param(
            {"run_cmd": run_command(MISSING_PROGRAM)}, 1, LDD_ERROR, id="no-program"
        ),
        pytest.param(
            {
                "run_cmd": run_command(
                    "/bin/echo", "$(resolve_hostname ghost_server hex)"
                )
            },
            101,
            UNRESOLVED,
            id="unresolved-address",
        ),
        pytest.param(
            {
                "run_cmd": run_command(
                    "/bin/echo", "$(resolve_hostname ghost_server hex)"
                ),
                "post_run_cmds": ["leave 1"],
            },
            1,
            UNRESOLVED,
            id="unresolved-address-then-a-failed-post-run-command",
        ),
        pytest.param(
            {"run_cmd": {}},
            102,
            f"Service '{SERVICE}' has nothing to run: no command ran",
            id="nothing-to-run",
        ),
        pytest.param(
            {"run_cmd": run_command("/bin/echo", "hi", "/no/such/folder")},
            1,
            "Failed to change to directory: /no/such/folder",
            id="no-working-directory",
        ),
        pytest.param(
            {"run_cmd": leaves(0), "pre_run_cmds": ["leave 0", "leave 3"]},
            3,
            "Command 2 in phase PRE_RUN exited with status 3",
            id="failed-pre-run-command",
        ),
        pytest.param(
            {"run_cmd": leaves(0), "compile_cmds": ["leave 4"]},
            4,
            "Command 1 in phase COMPILE exited with status 4",
            id="failed-compile-command",
        ),
    ],
)
def test_a_service_whose_run_command_never_started_is_failed_with_the_reason(
    tmp_path, phases, exit_code, reason
):
    container = Container(tmp_path, phases)

    assert container.start() == exit_code
    assert container.graded("exited", exit_code) == ("failed", exit_code, reason, False)


def test_a_service_read_before_its_run_command_is_failed(tmp_path):
    container = Container(tmp_path, {"run_cmd": leaves(0)})
    container.start()
    container.rewind_log_to("Executing main command...")

    assert container.graded("running", 0) == ("failed", None, NOT_STARTED, False)


# As the waits PANTHER adds after the compile step end: the exit ends the whole
# entrypoint, which logs nothing about it
GIVES_UP = "echo waiting\necho 'no server' >&2\nexit 1"


@pytest.mark.parametrize(
    ("phases", "exit_code"),
    [
        pytest.param({"post_compile_cmds": [GIVES_UP]}, 1, id="wait-that-gives-up"),
        pytest.param(
            {"pre_run_cmds": ["setup() { return 7; }", "setup"]},
            7,
            id="failing-function-call",
        ),
    ],
)
@pytest.mark.parametrize(
    ("state", "restarts", "count"),
    [
        pytest.param("exited", 0, "", id="ended"),
        pytest.param(
            "restarting", 4, "; Docker restarted it 4 times", id="between-two-restarts"
        ),
    ],
)
def test_an_entrypoint_that_ended_before_the_run_command_is_said_to_have_ended(
    tmp_path, phases, exit_code, state, restarts, count
):
    container = Container(tmp_path, {"run_cmd": leaves(0), **phases})

    assert container.start() == exit_code
    assert container.graded(state, exit_code, restarts) == (
        "failed",
        exit_code,
        f"The entrypoint ended with exit code {exit_code} before it started the run "
        f"command{count}",
        False,
    )


def test_an_empty_entrypoint_log_does_not_fail_a_program_that_ran(tmp_path):
    container = Container(tmp_path, {"run_cmd": leaves(0)})
    assert container.start() == 0
    container.entrypoint_log.write_text("")

    # The container's own record still says how it ended
    assert container.graded("exited", 0) == ("healthy", 0, None, True)
    assert container.graded("running", 0) == ("healthy", None, None, True)


@pytest.mark.parametrize(
    ("mode", "exit_code", "reason"),
    [
        # ldd reads the bare name from the working directory, the shell from PATH
        pytest.param(None, 127, "Command not found", id="not-found"),
        pytest.param(0o644, 126, "Command invoked cannot execute", id="not-executable"),
    ],
)
def test_a_program_the_shell_cannot_run_is_failed_with_the_reason(
    tmp_path, mode, exit_code, reason
):
    program = tmp_path / "server_program"
    program.touch()
    binary = program.name
    if mode is not None:
        program.chmod(mode)
        binary = str(program)
    container = Container(tmp_path, {"run_cmd": run_command(binary)})

    assert container.start() == exit_code
    status, shown_code, summary, _ = container.graded("exited", exit_code)
    assert (status, shown_code) == ("failed", exit_code)
    # The shell's own error follows when it is one the analysis knows
    assert summary.split("; ")[0] == reason


@pytest.mark.parametrize(
    ("phases", "container_code", "exit_code", "note"),
    [
        pytest.param(
            {"run_cmd": run_command("/bin/echo", "hi")}, 0, 0, None, id="echo"
        ),
        pytest.param({"run_cmd": leaves(124)}, 124, 124, "time limit", id="exit-124"),
        pytest.param({"run_cmd": times_out()}, 124, 124, "time limit", id="time-limit"),
        pytest.param(
            {"run_cmd": times_out(), "post_run_cmds": ["leave 3"]},
            3,
            124,
            "time limit; a post-run command ended with 3",
            id="time-limit-then-a-failed-post-run-command",
        ),
        pytest.param(
            {"run_cmd": leaves(0), "post_run_cmds": ["no-such-program now"]},
            127,
            0,
            "a post-run command ended with 127",
            id="exit-0-then-a-missing-post-run-program",
        ),
        pytest.param(
            {"run_cmd": leaves(0), "post_run_cmds": ["echo done\nexit 3"]},
            3,
            0,
            "the container ended with 3",
            id="exit-0-then-an-exit-in-a-post-run-command",
        ),
        pytest.param(
            {
                "run_cmd": run_command(
                    "/bin/echo", "HTTP status: 200, peer exited with code 1"
                )
            },
            0,
            0,
            None,
            id="a-code-in-the-programs-own-words",
        ),
    ],
)
def test_a_program_that_ended_normally_is_healthy_and_shows_its_code(
    tmp_path, phases, container_code, exit_code, note
):
    container = Container(tmp_path, phases)

    assert container.start() == container_code
    assert container.graded("exited", container_code) == (
        "healthy",
        exit_code,
        None,
        True,
    )
    assert container.health.exit_note == note


@pytest.mark.parametrize(
    ("command", "exit_code", "shown", "crashed"),
    [
        pytest.param(leaves(1), 1, "1", False, id="exit-1"),
        pytest.param(leaves(2), 2, "2", False, id="exit-2"),
        pytest.param(leaves(101), 101, "101", False, id="exit-101"),
        pytest.param(leaves(102), 102, "102", False, id="exit-102"),
        pytest.param(leaves(125), 125, "125", False, id="exit-125"),
        pytest.param(leaves(255), 255, "255", False, id="exit-255"),
        pytest.param(dies_by(6), 134, "134 (signal 6, SIGABRT)", True, id="abort"),
        pytest.param(dies_by(9), 137, "137 (signal 9, SIGKILL)", False, id="kill"),
        pytest.param(dies_by(11), 139, "139 (signal 11, SIGSEGV)", True, id="segv"),
        pytest.param(dies_by(15), 143, "143 (signal 15, SIGTERM)", False, id="term"),
    ],
)
def test_a_program_that_ended_with_an_error_is_failed_with_its_code(
    tmp_path, command, exit_code, shown, crashed
):
    container = Container(tmp_path, {"run_cmd": command})
    reason = f"The run command ended with exit code {shown}"

    assert container.start() == exit_code
    assert container.graded("exited", exit_code)[:3] == ("failed", exit_code, reason)
    assert container.health.crashed is crashed
    # Docker may still call the container up, or know nothing of it any more
    assert container.graded("running", 0)[:3] == ("failed", exit_code, reason)
    assert container.graded("created", 0)[:3] == ("failed", exit_code, reason)


STILL_RUNS = ("healthy", None, None, True)


def test_only_a_program_that_panther_did_not_stop_is_failed_by_a_kill(tmp_path):
    container = Container(tmp_path, {"run_cmd": leaves(0)})
    container.start()
    container.rewind_log_to("Executing post-run commands...")

    # PANTHER stops the container after the grade: it is up when it is read
    assert container.graded("running", 0) == STILL_RUNS
    # A kill that came before is somebody else's
    assert container.graded("exited", 137) == (
        "failed",
        137,
        "The container ended with exit code 137 (signal 9, SIGKILL) while the "
        "run command ran",
        True,
    )


@pytest.fixture
def traced(tmp_path):
    """Return a maker of containers whose command the real strace wrapper holds."""

    def make(command):
        service = Service({"run_cmd": command})
        service.role = "client"
        service.set_test_context(TEST_NAME)
        StraceEnvironment(
            StraceConfig(strace_binary="strace"),
            str(tmp_path / "strace"),
            "execution_environment",
            "strace",
            EventManager(),
        ).setup_environment(
            services_managers=[service],
            test_config=None,
            global_config=None,
            timestamp="now",
            plugin_manager=None,
        )
        phases = {
            name: [step if isinstance(step, str) else step["command"] for step in steps]
            for name, steps in service.run_cmd.items()
            if name != "run_cmd"
        }
        return Container(tmp_path, {**phases, "run_cmd": command})

    return make


def test_a_traced_program_that_still_runs_keeps_its_grade(traced):
    container = traced(leaves(0))
    assert container.start() == 0
    log = container.entrypoint_log.read_text()
    assert "Running command: strace -o " in log
    assert container.graded("exited", 0)[:2] == ("healthy", 0)

    container.rewind_log_to("Executing post-run commands...")

    assert container.graded("running", 0) == STILL_RUNS


def test_a_traced_program_that_crashed_is_failed(traced):
    container = traced(dies_by(11))

    assert container.start() == 139
    assert container.graded("exited", 139)[:2] == ("failed", 139)


@pytest.mark.parametrize(
    ("state", "exit_code", "grade", "reason"),
    [
        pytest.param(
            "restarting",
            3,
            ("failed", 3),
            "The run command ended with exit code 3; ",
            id="between-two-restarts",
        ),
        pytest.param(
            "exited",
            3,
            ("failed", 3),
            "The run command ended with exit code 3; ",
            id="given-up",
        ),
        pytest.param("exited", 0, ("degraded", 0), "", id="ended-well"),
        pytest.param("exited", 124, ("degraded", 124), "", id="time-limit"),
        pytest.param("running", 0, ("degraded", None), "", id="up"),
    ],
)
def test_a_restarted_service_is_graded_with_its_restart_count(
    tmp_path, state, exit_code, grade, reason
):
    container = Container(tmp_path, {"run_cmd": leaves(3)})
    container.start()
    container.start()

    assert container.graded(state, exit_code, restart_count=21) == (
        *grade,
        f"{reason}Docker restarted it 21 times",
        True,
    )


@pytest.mark.parametrize(
    ("binary", "reason", "runtime"),
    [
        (MISSING_PROGRAM, LDD_ERROR, False),
        ("server_program", "Command not found", True),
    ],
)
def test_a_loop_that_never_ran_read_while_it_starts_again_keeps_its_reason(
    tmp_path, binary, reason, runtime
):
    (tmp_path / "server_program").touch()
    container = Container(tmp_path, {"run_cmd": run_command(binary)})
    container.start()
    container.start()
    container.rewind_log_to("Executing main command...")

    assert container.graded("running", 0, restart_count=1) == (
        "failed",
        None,
        f"{reason}; Docker restarted it 1 time",
        runtime,
    )

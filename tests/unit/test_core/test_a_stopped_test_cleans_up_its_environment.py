"""A test stopped by Ctrl-C, or by an exit request, still cleans up after itself.

A ``KeyboardInterrupt`` or ``SystemExit`` that ends a test runs the test's
environment teardown: the outputs are collected, then the containers, volumes
and network go, and each execution environment is torn down. The same exception
is then raised again, whatever the teardown met. A teardown that the first
Ctrl-C cuts starts over. A second Ctrl-C ends it: no container is started to
hand files back, and the teardown is recorded as a failed one, with the command
that removes what is left. The report still says that the test was interrupted.

The experiment manager, the test cases and the Docker Compose environment are
the real ones; the phases before the teardown, docker, the clock and the owners
of the containers' files are replaced.
"""

import copy
import os
import resource
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config import ConfigurationManager
from panther.config.core.models.experiment import ExperimentConfig
from panther.core.exceptions.fast_fail import DockerComposeException
from panther.core.observer.management.event_manager import EventManager
from panther.core.reporting.status_collector import StatusCollector, TestStatus
from panther.core.test_cases.test_case_impl import TestCase
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import GdbEnvironment
from panther.plugins.environments.network_environment import root_containers
from panther.plugins.environments.network_environment.docker_compose import (
    docker_compose_lifecycle_manager,
    docker_compose_output_manager,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
    RemovedResourceCounts,
)
from panther.plugins.services.iut.quic.picoquic.picoquic import PicoquicServiceManager

#: What a test case runs before its teardown
PHASES = (
    "setup_services",
    "prepare_services",
    "setup_environment",
    "deploy_services",
    "execute_steps",
    "validate_assertions",
    "_run_tester_analysis",
)
#: The phase that ``phases`` replaces and one test needs
SET_UP_SERVICES = TestCase.setup_services
HOST_USER = 1000
#: What can stop a test, and with which arguments
STOPS = [(KeyboardInterrupt, ()), (SystemExit, (3,))]
MINIMAL = (
    Path(__file__).resolve().parents[3]
    / "experiment-config/base/experiment_config_example_minimal.yaml"
)
#: The line about a teardown that a second stop ended
STOPPED = "The teardown of test 'first test' was stopped by Ctrl-C or an exit request"
#: What one whole teardown asks of docker, in order
WHOLE = ["logs", "kill", "down", "hand-back", "sweep"]


class Docker:
    """Docker as the teardowns see it: each command answers, or raises once set."""

    WORDS = ("logs", "kill", "down", "inspect", "exec", "ps")

    def __init__(self):
        self.commands = []
        #: By word, the errors its next calls raise; None lets a call pass
        self.errors = {}
        self.running = True
        #: Whether a hand-back has finished: one that raised gave nothing back
        self.handed_back = False
        #: Whether a hand-back's container holds its name: its client was ended
        self.name_in_use = False
        #: The exit status of the next hand-back's container
        self.hand_back_status = 0

    def ask(self, word):
        """Note a command, and raise the next error set for it, if any."""
        self.commands.append(word)
        errors = self.errors.get(word)
        error = errors.pop(0) if errors else None
        if error is not None:
            raise error

    def execute_docker_command(self, docker_args, **_kwargs):
        """Stand in for the environment's docker commands."""
        word = next(word for word in self.WORDS if word in docker_args)
        self.ask(word)
        if word == "down":
            self.running = False
        said = {"ps": "server\n", "logs": "hello from the server\n"}
        stdout = said.get(word, "") if self.running else ""
        return subprocess.CompletedProcess(docker_args, 0, stdout, "")

    @property
    def order(self):
        """The commands that collect, remove or start something, in order."""
        return [word for word in self.commands if word in (*WHOLE, "rm")]


@pytest.fixture
def docker(monkeypatch):
    """Replace docker, the clock and the owner of what the server wrote."""
    stand_in = Docker()
    now = SimpleNamespace(seconds=0.0)
    lifecycle = docker_compose_lifecycle_manager
    monkeypatch.setattr(
        lifecycle,
        "time",
        SimpleNamespace(
            time=lambda: now.seconds,
            sleep=lambda s: setattr(now, "seconds", now.seconds + s),
        ),
    )

    def run(command, **_kwargs):
        # The hand-back's own commands: its container's start and its removal
        if command[1] == "rm":
            assert command[-1].endswith("-hand-back")
            stand_in.ask("rm")
            stand_in.name_in_use = False
        else:
            assert not stand_in.name_in_use
            stand_in.name_in_use = True
            stand_in.ask("hand-back")
            stand_in.name_in_use = False
            status, stand_in.hand_back_status = stand_in.hand_back_status, 0
            stand_in.handed_back = status == 0
            return subprocess.CompletedProcess(command, status, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    def sweep(**_kwargs):
        stand_in.ask("sweep")
        return RemovedResourceCounts()

    real_lstat = os.lstat

    def lstat(path, **kwargs):
        # The server's stdout.log is root's until a hand-back has run
        read = real_lstat(path, **kwargs)
        fields = list(read)
        written = Path(path).name == "stdout.log" and not stand_in.handed_back
        fields[4] = 0 if written else HOST_USER
        return os.stat_result(fields)

    monkeypatch.setattr(
        root_containers,
        "subprocess",
        SimpleNamespace(
            run=run,
            TimeoutExpired=subprocess.TimeoutExpired,
            CalledProcessError=subprocess.CalledProcessError,
        ),
    )
    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "getuid", lambda: HOST_USER)
    monkeypatch.setattr(NetworkEnvironmentUtils, "cleanup_docker_resources", sweep)
    return stand_in


def compose_environment(output_dir, docker, events=None, service=None):
    """Return a deployed Docker Compose environment that talks to ``docker``."""
    events = events or MagicMock()
    environment = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(output_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    environment.services_managers = [
        service or SimpleNamespace(service_name="server", environments={})
    ]
    environment.initialize(None, output_dir, events, None)
    environment.lifecycle_manager.docker_executor = docker
    environment.lifecycle_manager.port_manager = None
    environment.output_manager.docker_executor = docker
    Path(environment.lifecycle_manager.config_file_path).write_text(
        "services:\n  server:\n    image: picoquic:latest\n", encoding="utf-8"
    )
    written = Path(output_dir) / "logs" / "server" / "stdout.log"
    written.parent.mkdir(parents=True, exist_ok=True)
    written.write_text("hello", encoding="utf-8")
    return environment


@pytest.fixture
def phases():
    """Give every test case phases that do nothing, unless a test sets one."""
    patchers = {name: patch.object(TestCase, name) for name in PHASES}
    mocks = {name: patcher.start() for name, patcher in patchers.items()}
    mocks["_run_tester_analysis"].return_value = True
    yield mocks
    for patcher in patchers.values():
        patcher.stop()


@pytest.fixture
def started(real_experiment_manager, minimal_test_config, phases, docker):
    """A manager with two tests, the first of which has containers running."""
    manager = real_experiment_manager
    tests = [
        minimal_test_config.model_copy(update={"name": name})
        for name in ("first test", "second test")
    ]
    with patch.object(
        manager.plugin_manager, "validate_experiment_plugins", return_value=(True, [])
    ):
        manager.initialize_experiments(ExperimentConfig(tests=tests))
    manager.dry_run = False
    first = manager.test_cases[0]
    environment = compose_environment(first.test_experiment_dir, docker)
    first.environment_plugin_manager = [environment]
    yield SimpleNamespace(manager=manager, first=first, environment=environment)
    manager.cleanup()


def down_failed():
    """Return the error of a ``docker compose down`` that failed."""
    return DockerComposeException("down failed", "docker compose", 1, stderr="")


def add_gdb(case, **settings):
    """Give a test case a gdb environment, set up already."""
    gdb = GdbEnvironment(
        GdbConfig(**settings),
        str(case.test_experiment_dir),
        "execution_environment",
        "gdb",
        MagicMock(),
    )
    gdb.update_environment(None, None, None, None, None)
    case.environment_plugin_manager.append(gdb)
    case.execution_environment_plugins.append(gdb)
    return gdb


def stopped_by(manager):
    """Run the tests; return the interrupt or exit request that ended them."""
    with pytest.raises((KeyboardInterrupt, SystemExit)) as raised:
        manager.run_tests()
    return raised.value


def log_of(case):
    """Return the text of a test's own log."""
    return (case.test_experiment_dir / "test.log").read_text(encoding="utf-8")


def reported_error(manager):
    """Return the error the report gives the first test, which it says failed."""
    summary = StatusCollector(manager.experiment_dir).collect_experiment_summary()
    (test,) = [test for test in summary.tests if test.name == "0_first_test"]
    assert test.status == TestStatus.FAILED
    return test.error_message


def test_ctrl_c_during_the_steps_collects_the_logs_and_removes_everything(
    started, phases, docker
):
    """One whole teardown runs, then the run ends on the same interrupt."""
    interrupt = KeyboardInterrupt()
    phases["execute_steps"].side_effect = interrupt

    assert stopped_by(started.manager) is interrupt

    assert docker.order == WHOLE
    server_log = started.first.test_experiment_dir / "logs" / "server" / "server.log"
    assert server_log.read_text(encoding="utf-8") == "hello from the server\n"
    assert phases["execute_steps"].call_count == 1, "the second test did not run"
    assert started.manager.failed_teardowns() == []
    told = "tearing down its environment. Press Ctrl-C to stop the teardown."
    assert told in log_of(started.first)
    assert reported_error(started.manager) == "Test interrupted"


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("kind, code", STOPS, ids=["ctrl-c", "exit"])
def test_a_stop_in_any_phase_cleans_up_and_stays_what_it_was(
    started, phases, docker, phase, kind, code
):
    """An exit request keeps its status."""
    stop = kind(*code)
    phases[phase].side_effect = stop

    assert stopped_by(started.manager) is stop

    assert docker.order == WHOLE
    assert started.manager.failed_teardowns() == []


@pytest.mark.parametrize("kind, code", STOPS, ids=["ctrl-c", "exit"])
def test_a_stop_before_there_is_an_environment_speaks_of_none(
    started, phases, docker, kind, code
):
    """While the images are built, say: the services are stopped, without docker."""
    started.first.environment_plugin_manager = []
    SET_UP_SERVICES(started.first)
    (service,) = started.first.service_managers
    phases["prepare_services"].side_effect = stop = kind(*code)

    with patch.object(service, "stop", side_effect=service.stop) as stops:
        assert stopped_by(started.manager) is stop

    assert stops.call_count == 1
    assert docker.commands == []
    assert "tearing down its environment" not in log_of(started.first)
    assert started.manager.failed_teardowns() == []
    assert reported_error(started.manager) == "Test interrupted"


def test_a_ctrl_c_while_a_failure_is_reported_still_cleans_up(started, phases, docker):
    """The failure's own teardown had not begun."""
    phases["execute_steps"].side_effect = RuntimeError("boom")
    interrupt = KeyboardInterrupt()

    with patch.object(started.first.test_emitter, "emit_failed", side_effect=interrupt):
        assert stopped_by(started.manager) is interrupt

    assert docker.order == WHOLE


@pytest.mark.parametrize("outcome", ["passed", "failed", "raised"])
def test_a_teardown_cut_by_the_first_ctrl_c_starts_over(
    started, phases, docker, outcome
):
    """The cut one starts no container; the second one is whole, and no failure."""
    phases["_run_tester_analysis"].return_value = outcome != "failed"
    if outcome == "raised":
        phases["execute_steps"].side_effect = RuntimeError("boom")
    interrupt = KeyboardInterrupt()
    docker.errors["down"] = [interrupt]

    assert stopped_by(started.manager) is interrupt

    assert docker.order == ["logs", "kill", "down", *WHOLE]
    assert started.environment.teardown_complete is True
    assert started.manager.failed_teardowns() == []


@pytest.mark.parametrize("kind, code", STOPS, ids=["ctrl-c", "exit"])
def test_a_teardown_cut_in_the_hand_back_starts_over_without_its_container(
    started, docker, kind, code
):
    """The next hand-back removes the container first, so the name is free."""
    docker.errors["hand-back"] = [stop := kind(*code)]

    assert stopped_by(started.manager) is stop

    cut = ["logs", "kill", "down", "hand-back"]
    assert docker.order == [*cut, "kill", "down", "rm", "hand-back", "sweep"]
    assert docker.handed_back is True
    assert started.manager.failed_teardowns() == []


@pytest.mark.parametrize("kind, code", STOPS, ids=["ctrl-c", "exit"])
def test_one_more_ctrl_c_while_that_container_goes_ends_the_teardown(
    started, docker, kind, code
):
    """It is the second stop: no hand-back follows, and the first one is raised."""
    stop = kind(*code)
    docker.errors = {"hand-back": [stop], "rm": [KeyboardInterrupt()]}

    assert stopped_by(started.manager) is stop

    cut = ["logs", "kill", "down", "hand-back"]
    assert docker.order == [*cut, "kill", "down", "rm"]
    (failure,) = started.manager.failed_teardowns()
    assert failure["error"] == "it was stopped by Ctrl-C"


def test_a_ctrl_c_while_a_late_hand_backs_container_goes_frees_the_name(
    started, docker
):
    """The hand-back ran out of time; its container is removed by the next one."""
    interrupt = KeyboardInterrupt()
    late = subprocess.TimeoutExpired("docker", 60)
    docker.errors = {"hand-back": [late], "rm": [interrupt]}

    assert stopped_by(started.manager) is interrupt

    cut = ["logs", "kill", "down", "hand-back", "rm"]
    assert docker.order == [*cut, "kill", "down", "rm", "hand-back", "sweep"]
    assert docker.handed_back is True


@pytest.mark.parametrize(
    "ended, first, again",
    [
        ("whole", ["hand-back"], []),
        ("failed", ["hand-back"], ["hand-back"]),
        ("late", ["hand-back", "rm"], ["hand-back"]),
        ("stuck", ["hand-back", "rm"], ["rm", "hand-back"]),
    ],
    ids=["whole", "failed", "late", "stuck"],
)
def test_a_teardown_cut_in_the_sweep_starts_over(started, docker, ended, first, again):
    """A hand-back follows one that gave nothing back, and removes what it left."""
    docker.errors["sweep"] = [interrupt := KeyboardInterrupt()]
    docker.hand_back_status = 1 if ended == "failed" else 0
    if ended in ("late", "stuck"):
        docker.errors["hand-back"] = [subprocess.TimeoutExpired("docker", 60)]
    if ended == "stuck":
        docker.errors["rm"] = [subprocess.TimeoutExpired("docker", 10)]

    assert stopped_by(started.manager) is interrupt

    cut = ["logs", "kill", "down", *first, "sweep"]
    assert docker.order == [*cut, "kill", "down", *again, "sweep"]
    assert docker.handed_back is True
    assert started.manager.failed_teardowns() == []


@pytest.mark.parametrize("down_fails", [False, True], ids=["down", "failed-down"])
def test_a_second_ctrl_c_in_the_hand_back_ends_the_teardown(
    started, phases, docker, down_fails
):
    """No docker command follows; an error of the down is told beside the stop."""
    phases["execute_steps"].side_effect = first = KeyboardInterrupt()
    docker.errors["hand-back"] = [KeyboardInterrupt()]
    if down_fails:
        docker.errors["down"] = [down_failed()]

    assert stopped_by(started.manager) is first

    assert docker.order == ["logs", "kill", "down", "hand-back"]
    (failure,) = started.manager.failed_teardowns()
    told = "down failed; " if down_fails else ""
    assert failure["error"] == f"{told}it was stopped by Ctrl-C"


@pytest.mark.parametrize(
    "late", ["a service stops", "the environment is gone"], ids=["stop", "event"]
)
def test_a_late_first_ctrl_c_stops_a_service_and_gdb_again_without_harm(
    started, docker, late
):
    """Both bear it: no error is met, and the containers are removed once."""
    first = started.first
    SET_UP_SERVICES(first)
    (service,) = first.service_managers
    gdb = add_gdb(first, enable_core_dumps=False)
    interrupt = KeyboardInterrupt()
    pending = [interrupt]
    real_stop = service.stop

    def stop():
        real_stop()
        if late == "a service stops" and pending:
            raise pending.pop()

    def destroyed(**_kwargs):
        if pending:
            raise pending.pop()

    emitter = first.emitter_registry.environment_emitter
    with (
        patch.object(service, "stop", side_effect=stop) as stops,
        patch.object(
            gdb, "teardown_environment", side_effect=gdb.teardown_environment
        ) as gdb_teardowns,
        patch.object(emitter, "emit_environment_destroyed", side_effect=destroyed),
    ):
        assert stopped_by(started.manager) is interrupt

    assert stops.call_count == 2
    # The environments are no longer listed once the last service has stopped
    assert gdb_teardowns.call_count == (2 if late == "a service stops" else 1)
    assert "tearing down its environment" not in log_of(first)
    assert docker.order == WHOLE
    assert started.manager.failed_teardowns() == []
    assert reported_error(started.manager) == "Test interrupted"


@pytest.mark.parametrize("kind, code", STOPS, ids=["ctrl-c", "exit"])
def test_a_second_stop_ends_the_teardown_and_names_it(
    started, phases, docker, kind, code
):
    """The first stop is raised; what is left, and how to remove it, is told.

    gdb's environment leaves nothing up, so it is not told.
    """
    add_gdb(started.first, enable_core_dumps=False)
    first = KeyboardInterrupt()
    phases["execute_steps"].side_effect = first
    docker.errors["down"] = [kind(*code)]
    by = "Ctrl-C" if kind is KeyboardInterrupt else "SystemExit(3)"

    assert stopped_by(started.manager) is first

    assert docker.order == ["logs", "kill", "down"], "no container was started"
    compose_file = started.environment.lifecycle_manager.config_file_path
    (failure,) = started.manager.failed_teardowns()
    project = started.environment.network_name
    down = f"-p {project} down -v --remove-orphans"
    assert failure == {
        "test": "first test",
        "folder": started.first.test_experiment_dir.name,
        "environment": "DockerComposeEnvironment",
        "error": f"it was stopped by {by}",
        "command": (
            "env COMPOSE_PROJECT_NAME= "
            f"docker compose -f {shlex.quote(str(compose_file))} {down} || "
            f"env COMPOSE_PROJECT_NAME={project} COMPOSE_FILE= "
            f"docker compose --project-directory / {down}"
        ),
    }
    assert f"WARNING - {STOPPED}" in log_of(started.first)
    assert reported_error(started.manager) == "Test interrupted"


@pytest.mark.parametrize("late", ["services", "event", "folders"])
def test_a_second_ctrl_c_with_everything_gone_warns_of_nothing(
    started, phases, docker, late
):
    """The containers are removed, and gdb says nothing: one INFO line is all."""
    add_gdb(started.first, enable_core_dumps=False)
    phases["execute_steps"].side_effect = first = KeyboardInterrupt()
    second = KeyboardInterrupt()
    if late == "services":
        cut = patch.object(started.first, "teardown_services", side_effect=second)
    elif late == "event":
        cut = patch.object(
            started.first.test_emitter, "emit_teardown_completed", side_effect=second
        )
    else:
        cut = patch(
            "panther.core.outputs.output_cleanup.remove_empty_directories",
            side_effect=second,
        )

    with cut as called:
        assert stopped_by(started.manager) is first

    assert called.call_count == 1
    assert docker.order == WHOLE
    assert f"INFO - {STOPPED}" in log_of(started.first)
    assert started.manager.failed_teardowns() == []
    assert reported_error(started.manager) == "Test interrupted"


@pytest.mark.parametrize(
    "stops, late",
    [(1, "announced"), (2, "announced"), (2, "services")],
    ids=["only", "second", "second-later"],
)
def test_a_ctrl_c_after_a_failed_down_leaves_its_error_told(
    started, phases, docker, stops, late
):
    """The environment says it is torn down, but its containers are still there."""
    interrupts = [KeyboardInterrupt() for _ in range(stops)]
    if stops == 2:
        phases["execute_steps"].side_effect = interrupts[0]
    docker.errors["down"] = [down_failed()]
    if late == "announced":
        owner, name = started.environment, "notify_environment_teardown"
    else:
        owner, name = started.first, "teardown_services"

    with patch.object(owner, name, side_effect=[interrupts[-1], None]):
        assert stopped_by(started.manager) is interrupts[0]

    assert docker.running
    (failure,) = started.manager.failed_teardowns()
    assert failure["error"] == "down failed"
    assert failure["command"].startswith("env COMPOSE_PROJECT_NAME=")
    assert (f"INFO - {STOPPED}" in log_of(started.first)) is (stops == 2)


def test_a_down_that_fails_does_not_hide_the_interrupt(started, phases, docker):
    """The files are handed back, and the error of the down is told."""
    interrupt = KeyboardInterrupt()
    phases["execute_steps"].side_effect = interrupt
    docker.errors["down"] = [down_failed()]

    assert stopped_by(started.manager) is interrupt

    assert docker.order == ["logs", "kill", "down", "hand-back"]
    (failure,) = started.manager.failed_teardowns()
    assert failure["error"] == "down failed"


def test_an_error_around_the_teardown_does_not_hide_the_interrupt(
    started, phases, docker
):
    """A teardown that cannot start is recorded with the error it met."""
    interrupt = KeyboardInterrupt()
    phases["execute_steps"].side_effect = interrupt

    with patch.object(
        started.first.test_emitter,
        "emit_teardown_started",
        side_effect=RuntimeError("no event"),
    ):
        assert stopped_by(started.manager) is interrupt

    assert docker.order == []
    (failure,) = started.manager.failed_teardowns()
    assert failure["error"] == "no event"
    told = "ERROR - The teardown of test 'first test' met an error: no event"
    assert told in log_of(started.first)


def test_a_third_ctrl_c_does_not_hide_the_first(started, phases, docker):
    """The first interrupt is raised even when recording the second is cut."""
    first, third = KeyboardInterrupt(), KeyboardInterrupt()
    phases["execute_steps"].side_effect = first
    docker.errors["down"] = [KeyboardInterrupt()]

    record = patch.object(started.first, "_record_failed_teardown", side_effect=third)
    with record as recording:
        assert stopped_by(started.manager) is first

    assert recording.call_count == 1


def test_a_second_ctrl_c_after_the_environments_own_error_keeps_that_error(
    started, phases, docker
):
    """The environment that failed by itself is not said to have been stopped."""
    phases["execute_steps"].side_effect = KeyboardInterrupt
    registration = MagicMock(side_effect=PermissionError(13, "Permission denied"))
    started.environment.output_manager.perform_final_output_registration = registration

    with patch.object(
        started.first, "teardown_services", side_effect=KeyboardInterrupt
    ):
        stopped_by(started.manager)

    (failure,) = started.manager.failed_teardowns()
    assert failure["error"] == "[Errno 13] Permission denied"
    assert failure["command"].startswith("env COMPOSE_PROJECT_NAME=")


def test_a_ctrl_c_after_the_teardown_does_not_run_it_again(started, docker):
    """The environment is gone already when the test's end is announced."""
    interrupt = KeyboardInterrupt()
    emitter = started.first.test_emitter

    with (
        patch.object(emitter, "emit_completed", side_effect=interrupt),
        patch.object(emitter, "emit_teardown_started") as teardowns,
    ):
        assert stopped_by(started.manager) is interrupt

    assert teardowns.call_count == 1
    assert docker.order == WHOLE
    assert "tearing down its environment" not in log_of(started.first)


def test_a_ctrl_c_between_two_tests_tears_nothing_down(started, phases, docker):
    """The first test cleaned up after itself; the second had not started."""
    save = started.manager._save_test_configuration

    def interrupted_save(test_config, test_dir):
        if test_config.name == "second test":
            raise KeyboardInterrupt
        save(test_config, test_dir)

    with patch.object(started.manager, "_save_test_configuration", interrupted_save):
        stopped_by(started.manager)

    assert docker.order == WHOLE
    assert phases["setup_services"].call_count == 1


def test_a_ctrl_c_puts_back_the_core_limit_gdb_lifted(
    started, phases, docker, monkeypatch
):
    """The execution environments are torn down too, gdb's core limit with them."""
    original = (0, resource.RLIM_INFINITY)
    limit = SimpleNamespace(now=original)
    monkeypatch.setattr(resource, "getrlimit", lambda _which: limit.now)
    monkeypatch.setattr(
        resource, "setrlimit", lambda _which, new: setattr(limit, "now", new)
    )
    add_gdb(started.first, enable_core_dumps=True)
    assert limit.now == (resource.RLIM_INFINITY, resource.RLIM_INFINITY)
    phases["execute_steps"].side_effect = KeyboardInterrupt

    stopped_by(started.manager)

    assert limit.now == original


@pytest.mark.parametrize("graded", [False, True], ids=["before-the-grades", "after"])
@pytest.mark.parametrize("kind, code", STOPS, ids=["ctrl-c", "exit"])
def test_a_stop_while_a_tools_reports_are_awaited_still_cleans_up(
    started, phases, docker, monkeypatch, kind, code, graded
):
    """The wait before a collection is cut; one whole teardown follows it.

    The reports are asked for before the grades when the tester has ended, and
    at the teardown of a test without a tester.
    """
    environment = started.environment
    (server,) = environment.services_managers
    environment.output_manager.stops_on_request["server"] = True
    if not graded:
        server.is_tester = lambda: False
        environment.services_managers.append(
            SimpleNamespace(
                service_name="tester", environments={}, is_tester=lambda: True
            )
        )
        # The first thing that the grading does
        phases["_run_tester_analysis"].side_effect = (
            lambda: started.first.output_analyzer.collect_outputs()
        )
    log = started.first.test_experiment_dir / "logs/server/server_entrypoint.log"
    log.write_text("[2026-01-01 00:00:00] Running command: server\n")
    stop = kind(*code)
    asked = []
    answer = docker.execute_docker_command

    def execute(docker_args, **kwargs):
        said = str(docker_args[-1] == "server").lower()
        if "--signal=USR1" in docker_args:
            said = docker_args[-1]
            asked.append((said, environment.output_manager.test_is_over))
        elif "{{.State.Running}}" not in docker_args:
            return answer(docker_args, **kwargs)
        return subprocess.CompletedProcess(docker_args, 0, said, "")

    def cut(_seconds):
        raise stop

    monkeypatch.setattr(docker, "execute_docker_command", execute)
    monkeypatch.setattr(
        docker_compose_output_manager,
        "time",
        SimpleNamespace(monotonic=lambda: 0.0, sleep=cut),
    )

    assert stopped_by(started.manager) is stop

    assert asked == [("server", graded)]
    assert docker.order == WHOLE
    assert started.manager.failed_teardowns() == []


def picoquic_client(additional_parameters):
    """Return a real service manager, whose commands are made when first read."""
    _, experiment = ConfigurationManager().load_full_config(str(MINIMAL))
    service = experiment.tests[0].services["picoquic_client"]
    block = copy.deepcopy(service.version.client)
    block["protocol"]["additional_parameters"] = additional_parameters
    service.version.client = block
    return PicoquicServiceManager(
        service_config_to_test=service,
        service_type=service.implementation.type,
        protocol=service.protocol,
        implementation_name=service.implementation.name,
        event_manager=None,
    )


@pytest.mark.parametrize("raises", [False, True], ids=["never-made", "raises"])
def test_a_teardown_makes_no_commands(started, phases, docker, raises):
    """A set-up that failed over a service's commands, or before, is undone whole."""
    service = picoquic_client("--sni 'unclosed" if raises else "")
    events = EventManager()
    environment = compose_environment(
        started.first.test_experiment_dir, docker, events, service
    )
    started.first.environment_plugin_manager = [environment]
    assert events.get_observer_by_type(DockerComposeEnvironment) is environment

    def set_up():
        if raises:
            # What the environment does first with a service
            service.finalize_commands()
        raise RuntimeError("no commands were made")

    set_ups = phases["setup_environment"]
    set_ups.side_effect = set_up
    with patch.object(
        service, "initialize_commands", wraps=service.initialize_commands
    ) as made:
        started.manager.run_tests()

    assert ("cannot be split into shell words" in log_of(started.first)) is raises
    # The stand-in docker has no log of this service's container
    assert docker.order == [word for word in WHOLE if word != "logs"]
    assert started.manager.failed_teardowns() == []
    ends = [
        type(event).__name__
        for _, event in events.get_event_history()
        if type(event).__name__.startswith("EnvironmentTeardown")
    ]
    assert ends[-1] == "EnvironmentTeardownCompletedEvent"
    assert "EnvironmentTeardownFailedEvent" not in ends
    assert events.get_observer_by_type(DockerComposeEnvironment) is None
    # Both tests of the run set this service up; no teardown adds a call
    assert made.call_count == (set_ups.call_count if raises else 0)

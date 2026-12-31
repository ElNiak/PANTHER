"""A service's stopped event reports the exit code its container really ended with.

Docker Compose teardown saves each container's ``docker inspect`` output before
it kills the containers. The output manager also hands the inspected state to
the service's manager, so the service's stopped event carries the container's
real exit code. A container still running at that moment has no exit code yet,
and a service whose state could not be read reports none. The manager also
keeps how often Docker restarted the container and the code of its last exit,
which the service health analysis reads.
"""

import json
import logging
from types import SimpleNamespace

import pytest

from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import ServiceStoppedEvent
from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (  # noqa: E501
    DockerComposeOutputManager,
)
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.services.service_event_mixin import ServiceManagerEventMixin
from panther.plugins.services.services_interface import IServiceManager

SERVICE = "ivy_tester"


def inspect_text(status, exit_code):
    """Return ``docker inspect`` output for one container in the given state.

    Args:
        status: The container's ``State.Status``.
        exit_code: The container's ``State.ExitCode``.

    Returns:
        The JSON text ``docker inspect`` prints.
    """
    return json.dumps([{"State": {"Status": status, "ExitCode": exit_code}}])


class FakeDockerExecutor:
    """Answer the docker commands the output manager runs, without Docker."""

    def __init__(self, inspect_answers):
        """Keep the answers to give to the successive ``docker inspect`` calls.

        The arguments of each inspect call are kept in ``inspect_calls``.

        Args:
            inspect_answers: One entry per inspect call, in order: the text to
                print, or an exception to raise.
        """
        self.inspect_answers = list(inspect_answers)
        self.inspect_calls = []

    def execute_docker_command(
        self, docker_args, timeout=300, check=True, log_prefix=None
    ):
        """Return a canned result for the docker subcommand in ``docker_args``.

        Args:
            docker_args: The docker command's arguments; the first is the verb.
            timeout: Ignored.
            check: Ignored.
            log_prefix: Ignored.

        Returns:
            An object with ``stdout`` and ``returncode``, as the executor returns.

        Raises:
            Exception: The next inspect answer, when it is an exception.
        """
        verb = docker_args[0]
        if verb == "ps":
            return SimpleNamespace(stdout=f"{SERVICE}\n", returncode=0)
        if verb == "logs":
            return SimpleNamespace(stdout="tester trace\n", returncode=0)
        if verb == "inspect":
            self.inspect_calls.append(list(docker_args))
            answer = self.inspect_answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(stdout=answer, returncode=0)
        return SimpleNamespace(stdout="", returncode=1)


class RecordingEventManager:
    """Keep every event the emitters send, in order."""

    def __init__(self):
        """Start with no events."""
        self.events = []

    def notify(self, event):
        """Keep the event.

        Args:
            event: The event an emitter sent.
        """
        self.events.append(event)


class StandInManager(ServiceManagerEventMixin, IServiceManager):
    """A service manager with the real stop() and event mixin, and no templates."""

    def __init__(self, event_manager):
        """Set only what stop() and its events read.

        Args:
            event_manager: Receives the manager's events.
        """
        IPlugin.__init__(self)
        self.service_name = SERVICE
        self.implementation_name = "panther_ivy"
        self.service_type = "testers"
        self.event_emitter = ServiceEventEmitter(event_manager)


class ListHandler(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        """Start with no records."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep the record.

        Args:
            record: The record the logger emitted.
        """
        self.records.append(record)


def teardown(tmp_path, inspect_answers, collections=1):
    """Collect the outputs as teardown does, then stop the service.

    Args:
        tmp_path: The run's output folder.
        inspect_answers: The answers of the successive ``docker inspect`` calls.
        collections: How many times the outputs are collected before the stop.

    Returns:
        The stopped event and the messages of the WARNINGs the output manager
        logged.
    """
    events = RecordingEventManager()
    manager = StandInManager(events)
    logger = logging.getLogger("compose-teardown-exit-code-test")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = ListHandler()
    logger.addHandler(handler)
    try:
        output_manager = DockerComposeOutputManager(
            tmp_path,
            logger=logger,
            docker_executor=FakeDockerExecutor(inspect_answers),
        )
        for _ in range(collections):
            output_manager.copy_container_outputs_to_host([manager])
    finally:
        logger.removeHandler(handler)
    manager.stop()
    (stopped,) = [e for e in events.events if isinstance(e, ServiceStoppedEvent)]
    warnings = [
        record.getMessage()
        for record in handler.records
        if record.levelno == logging.WARNING
    ]
    return stopped, warnings


def test_an_exited_container_reports_its_exit_code(tmp_path):
    stopped, _ = teardown(tmp_path, [inspect_text("exited", 124)])

    assert stopped.data["exit_code"] == 124
    assert stopped.data["reason"] == "Container exited with code 124"


def test_a_container_still_running_reports_no_exit_code(tmp_path):
    stopped, _ = teardown(tmp_path, [inspect_text("running", 0)])

    assert stopped.data["exit_code"] is None
    assert stopped.data["reason"] == "Container still running at teardown"


def test_a_failed_later_inspect_clears_the_earlier_reading(tmp_path):
    stopped, _ = teardown(
        tmp_path,
        [inspect_text("running", 0), OSError("the docker daemon went away")],
        collections=2,
    )

    assert stopped.data["exit_code"] is None
    assert stopped.data["reason"] == "Stopped at teardown"


@pytest.mark.parametrize(
    ("status", "exit_code", "expected_code", "expected_reason"),
    [
        ("created", 0, None, "Container in state created at teardown"),
        ("restarting", 1, None, "Container in state restarting at teardown"),
        ("dead", 255, 255, "Container dead with code 255"),
        ("exited", True, None, "Container in state exited at teardown"),
    ],
)
def test_each_container_state_reports_its_code_and_reason(
    tmp_path, status, exit_code, expected_code, expected_reason
):
    stopped, _ = teardown(tmp_path, [inspect_text(status, exit_code)])

    assert stopped.data["exit_code"] == expected_code
    assert stopped.data["reason"] == expected_reason


def recorded(tmp_path, inspect_answers):
    """Collect the outputs once per answer and return what the manager keeps.

    Args:
        tmp_path: The run's output folder.
        inspect_answers: The answers of the successive ``docker inspect`` calls.

    Returns:
        The manager's restart count and last exit code.
    """
    manager = StandInManager(RecordingEventManager())
    output_manager = DockerComposeOutputManager(
        tmp_path, docker_executor=FakeDockerExecutor(inspect_answers)
    )
    for _ in inspect_answers:
        output_manager.copy_container_outputs_to_host([manager])
    return manager.container_restart_count, manager.container_last_exit_code


def restarted_text(status, exit_code, restart_count):
    """Return ``docker inspect`` output of a container Docker restarted."""
    state = {"Status": status, "ExitCode": exit_code}
    return json.dumps([{"State": state, "RestartCount": restart_count}])


@pytest.mark.parametrize(
    ("status", "exit_code", "restart_count", "expected"),
    [
        ("restarting", 3, 21, (21, 3)),
        ("exited", 0, 5, (5, 0)),
        # ExitCode reads 0 while the container is up: no exit is meant by it
        ("running", 0, 21, (21, None)),
        ("paused", 0, 21, (21, None)),
        # A container that never started has had no exit either
        ("created", 0, 0, (0, None)),
        ("exited", 1, 0, (0, 1)),
        ("exited", True, True, (None, None)),
        ("exited", "1", "2", (None, None)),
        ("exited", None, None, (None, None)),
    ],
)
def test_the_restart_count_and_the_last_exit_code_are_kept(
    tmp_path, status, exit_code, restart_count, expected
):
    assert (
        recorded(tmp_path, [restarted_text(status, exit_code, restart_count)])
        == expected
    )


def test_an_inspect_without_a_restart_count_keeps_none(tmp_path):
    assert recorded(tmp_path, [inspect_text("exited", 1)]) == (None, 1)


def test_a_failed_later_inspect_clears_the_restart_count(tmp_path):
    answers = [restarted_text("restarting", 3, 21), OSError("the daemon went away")]

    assert recorded(tmp_path, answers) == (None, None)


def test_no_status_drops_the_exit_codes_and_the_restart_count():
    manager = StandInManager(RecordingEventManager())
    manager.record_container_state("exited", 1, 3)

    manager.record_container_state(None, 1, 3)

    assert manager.container_exit_code is None
    assert manager.container_last_exit_code is None
    assert manager.container_restart_count is None


def test_the_state_is_kept_when_the_inspect_file_cannot_be_written(tmp_path):
    # A folder at the inspect file's path makes writing the file fail
    (tmp_path / "logs" / SERVICE / f"{SERVICE}_inspect.json").mkdir(parents=True)

    stopped, warnings = teardown(tmp_path, [inspect_text("exited", 7)])

    assert stopped.data["exit_code"] == 7
    assert stopped.data["reason"] == "Container exited with code 7"
    assert any(
        f"Could not save docker inspect for {SERVICE}" in warning
        for warning in warnings
    )


@pytest.mark.parametrize(
    "inspect_output",
    [
        "not json",
        json.dumps([{"State": None}]),
        json.dumps({"State": {"Status": "exited", "ExitCode": 1}}),
        json.dumps([{"State": {}}]),
        json.dumps([{"State": {"ExitCode": 3}}]),
        json.dumps([{"State": {"Status": 5, "ExitCode": 1}}]),
        json.dumps([{"State": {"Status": "", "ExitCode": 1}}]),
        "null",
        json.dumps([{}]),
        json.dumps([{"State": {"Status": True, "ExitCode": 1}}]),
        json.dumps([{"State": {"Status": "  ", "ExitCode": 1}}]),
    ],
)
def test_an_unreadable_inspect_is_still_saved_and_reports_no_exit_code(
    tmp_path, inspect_output
):
    stopped, warnings = teardown(tmp_path, [inspect_output])

    assert stopped.data["exit_code"] is None
    assert stopped.data["reason"] == "Stopped at teardown"
    inspect_file = tmp_path / "logs" / SERVICE / f"{SERVICE}_inspect.json"
    assert inspect_file.read_text() == inspect_output
    assert len(warnings) == 1
    assert SERVICE in warnings[0]


@pytest.mark.parametrize(
    ("inspect_output", "reason"),
    [
        (
            json.dumps({"State": {"Status": "exited", "ExitCode": 1}}),
            "it printed no list",
        ),
        ("null", "it printed no list"),
        (json.dumps("exited"), "it printed no list"),
        (json.dumps([{}]), "its container has no State object"),
        (json.dumps([None]), "its container has no State object"),
        (json.dumps([5]), "its container has no State object"),
        (json.dumps([{"State": None}]), "its container has no State object"),
        (json.dumps([{"State": "exited"}]), "its container has no State object"),
        (json.dumps([{"State": {}}]), "its State has no text Status"),
        (json.dumps([{"State": {"ExitCode": 3}}]), "its State has no text Status"),
        (
            json.dumps([{"State": {"Status": 5, "ExitCode": 1}}]),
            "its State has no text Status",
        ),
        (
            json.dumps([{"State": {"Status": "", "ExitCode": 1}}]),
            "its State has no text Status",
        ),
        (
            json.dumps([{"State": {"Status": True, "ExitCode": 1}}]),
            "its State has no text Status",
        ),
        (
            json.dumps([{"State": {"Status": "  ", "ExitCode": 1}}]),
            "its State has no text Status",
        ),
    ],
)
def test_an_unreadable_inspect_warning_says_what_it_lacks(
    tmp_path, inspect_output, reason
):
    _, warnings = teardown(tmp_path, [inspect_output])

    assert warnings == [
        f"Could not read the container state of {SERVICE} from docker inspect: "
        f"{reason}"
    ]


def test_an_inspect_that_finds_no_container_says_so(tmp_path):
    stopped, warnings = teardown(tmp_path, ["[]"])

    assert stopped.data["exit_code"] is None
    assert stopped.data["reason"] == "Stopped at teardown"
    assert len(warnings) == 1
    assert SERVICE in warnings[0]
    assert "from docker inspect: it found no container" in warnings[0]


def test_only_a_container_of_the_services_name_is_inspected(tmp_path):
    # An image, network or volume of the same name must not be saved as the
    # container's inspect output
    executor = FakeDockerExecutor([inspect_text("exited", 0)])
    output_manager = DockerComposeOutputManager(tmp_path, docker_executor=executor)

    output_manager.copy_container_outputs_to_host(
        [SimpleNamespace(service_name=SERVICE)]
    )

    assert executor.inspect_calls == [["inspect", "--type", "container", SERVICE]]


def test_a_service_without_a_state_recorder_is_still_collected(tmp_path):
    output_manager = DockerComposeOutputManager(
        tmp_path,
        docker_executor=FakeDockerExecutor([inspect_text("exited", 124)]),
    )

    output_manager.copy_container_outputs_to_host(
        [SimpleNamespace(service_name=SERVICE)]
    )

    inspect_file = tmp_path / "logs" / SERVICE / f"{SERVICE}_inspect.json"
    assert json.loads(inspect_file.read_text())[0]["State"]["ExitCode"] == 124

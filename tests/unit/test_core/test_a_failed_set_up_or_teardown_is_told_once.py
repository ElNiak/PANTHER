"""An environment's failed set-up or teardown is told once, with its reason.

A set-up that fails leaves one ``environment.setup_failed`` row in the test's
``error_events.jsonl``, with the error's text and type, whichever step of it
failed and whichever environment met it. A teardown that met an error, one the
environment went on after included, is sent as failed and not as completed. The
event log names the environment, the reason and the kind of error.

The experiment manager, the test cases, the event manager, its observers and the
environments are the real ones. The test cases' other phases, and docker, are
replaced.
"""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.experiment import ExperimentConfig, TestConfig
from panther.core.events.environment.emitter import EnvironmentEventEmitter
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.observer.impl.logger_observer import LoggerObserver
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.test_case_impl import TestCase
from panther.plugins.environments.environment_event_methods import (
    EnvironmentPluginEventMixin,
)
from panther.plugins.environments.environment_interface import IEnvironmentPlugin
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.plugin_manager import PluginManager

#: What a test case runs between its start and its outcome, but for the set-up
OTHER_PHASES = (
    "setup_services",
    "prepare_services",
    "deploy_services",
    "execute_steps",
    "validate_assertions",
    "teardown_environment",
)
FAILED, COMPLETED = "environment.setup_failed", "environment.setup_completed"
#: The name that a Docker Compose environment gives itself in its events
COMPOSE = "docker_compose_docker_compose"
ERROR = "no room for the files"


class Heard:
    """Record the environment events that the event manager delivers."""

    def __init__(self):
        """Start with no event."""
        self.events = []

    def on_event(self, event):
        """Keep an environment's event."""
        if event.get_type().startswith("environment."):
            self.events.append(event)

    def of(self, *types):
        """Return the events of these types, in order."""
        return [event for event in self.events if event.get_type() in types]


def event_logger(folder):
    """Return a logger observer that writes a folder's ``event.log``."""
    return LoggerObserver(output_file=str(folder / "event.log"), log_to_console=False)


@pytest.fixture
def run(real_experiment_manager):
    """Run tests whose set-up is the real one, and give what they left.

    Yields:
        A function from the tests' names and the execution environments of each
        to the manager, once the tests ran, and to the events heard.
    """
    manager = real_experiment_manager
    patchers = [
        *(patch.object(TestCase, name) for name in OTHER_PHASES),
        patch.object(
            OutputAnalyzer,
            "run_tester_analysis",
            return_value={"tester": {"status": "completed", "results": {"passed": 1}}},
        ),
        patch.object(OutputAnalyzer, "run_service_health_analysis", return_value=[]),
        patch.object(DockerComposeEnvironment, "prepare_environment"),
        patch.object(DockerComposeEnvironment, "generate_environment_services"),
    ]

    def run(*names, execution=()):
        tests = [
            TestConfig(
                name=name,
                network_environment={"type": "docker_compose"},
                execution_environment=[
                    {"type": kind, "output_format": "normal"} for kind in execution
                ],
                services={
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                    }
                },
            )
            for name in names
        ]
        with patch.object(
            manager.plugin_manager,
            "validate_experiment_plugins",
            return_value=(True, []),
        ):
            manager.initialize_experiments(ExperimentConfig(tests=tests))
        manager.dry_run = False
        heard = Heard()
        manager.event_manager.register_observer(heard)
        manager.event_manager.register_observer(event_logger(manager.logs_dir))
        manager.run_tests()
        return manager, heard

    for patcher in patchers:
        patcher.start()
    yield run
    for patcher in patchers:
        patcher.stop()
    manager.cleanup()


def rows(folder, name, event_type):
    """Return the rows of one event type in a file of a test's folder."""
    path = folder / name
    if not path.exists():
        return []
    stored = map(json.loads, path.read_text(encoding="utf-8").splitlines())
    return [row for row in stored if row.get("event_type") == event_type]


def event_log(manager):
    """Return the lines of the event log, without colour codes."""
    log = manager.logs_dir / "event.log"
    text = re.sub(r"\x1b\[[0-9;]*m", "", log.read_text(encoding="utf-8"))
    return text.splitlines()


def fails_at(owner, name, error=None):
    """Make a method raise, as the step of a set-up that fails."""
    return patch.object(owner, name, side_effect=error or OSError(ERROR))


STEPS = {
    "created": (PluginManager, "create_environment_manager", "docker_compose"),
    "initialized": (DockerComposeEnvironment, "initialize", "docker_compose"),
    "updated": (DockerComposeEnvironment, "update_environment", COMPOSE),
    "prepared": (DockerComposeEnvironment, "prepare_environment", COMPOSE),
    "generated": (DockerComposeEnvironment, "generate_environment_services", COMPOSE),
}


@pytest.mark.parametrize("step", STEPS)
def test_a_set_up_that_fails_at_any_step_leaves_one_row(run, step):
    """The row is written once, and the test fails with the step's own error."""
    owner, name, teller = STEPS[step]

    with fails_at(owner, name):
        manager, heard = run("a test")

    (event,) = heard.of(FAILED)
    assert teller in event.entity_id
    folder = manager.test_cases[0].test_experiment_dir
    for file in ("error_events.jsonl", "events.jsonl"):
        (row,) = rows(folder, file, FAILED)
        assert row["error_message"] == ERROR
        assert row["data"]["error_details"] == {"error_type": "OSError"}
    (failed,) = rows(folder, "error_events.jsonl", "test.failed")
    assert failed["error_message"] == ERROR
    assert heard.of(COMPLETED) == []


@pytest.mark.parametrize(
    "attribute, error_type",
    [("output_dir", "NotADirectoryError"), ("templates_dir", "TypeError")],
)
def test_a_folder_that_cannot_be_used_is_told(run, tmp_path, attribute, error_type):
    """The environment reads both folders before it is prepared, and tells that too."""
    (tmp_path / "a file").touch()
    folders = {
        "output_dir": tmp_path / "a file" / "outputs",
        "templates_dir": object(),
    }

    def update(environment, *_given):
        setattr(environment, attribute, folders[attribute])

    with patch.object(DockerComposeEnvironment, "update_environment", update):
        manager, heard = run("a test")

    (event,) = heard.of(FAILED)
    assert COMPOSE in event.entity_id
    assert event.error_details == {"error_type": error_type}
    folder = manager.test_cases[0].test_experiment_dir
    assert len(rows(folder, "error_events.jsonl", FAILED)) == 1


def test_the_event_log_gives_the_reason_of_a_failed_set_up(run):
    """One line names the environment, the error's text and its type."""
    with fails_at(DockerComposeEnvironment, "prepare_environment"):
        manager, _heard = run("a test")

    (line,) = [text for text in event_log(manager) if "nvironment setup f" in text]
    assert f"Environment setup failed: {COMPOSE} - {ERROR} (type: OSError)" in line


def test_each_test_that_fails_alike_has_its_row(run):
    """The second test's failure is no copy of the first one's."""
    with fails_at(DockerComposeEnvironment, "prepare_environment"):
        manager, heard = run("first", "second")

    assert len(heard.of(FAILED)) == 2
    for case in manager.test_cases:
        folder = case.test_experiment_dir
        assert len(rows(folder, "error_events.jsonl", FAILED)) == 1


def test_a_set_up_that_works_stores_and_logs_no_failure(run):
    """The control: the test's set-up is told as completed."""
    manager, heard = run("a test", execution=("strace",))

    assert heard.of(FAILED) == []
    assert len(heard.of(COMPLETED)) == 2
    folder = manager.test_cases[0].test_experiment_dir
    assert not (folder / "error_events.jsonl").exists()
    log = "\n".join(line for line in event_log(manager) if "nvironment" in line)
    assert "environment.setup_completed" in log and "failed" not in log
    assert (manager.passed_test_count, manager.failed_test_count) == (1, 0)


@pytest.mark.parametrize("tells", [True, False], ids=["tells", "says nothing"])
def test_an_execution_environments_failure_is_told_once(run, tells):
    """The environment that met it names it, or else the network environment."""

    def set_up_strace(strace, **given):
        if tells:
            IEnvironmentPlugin.setup_environment(
                strace, execution_environment=[], **given
            )
        raise OSError(ERROR)

    def generate(environment, **_given):
        environment.setup_execution_plugins("now")

    with (
        patch.object(StraceEnvironment, "setup_environment", set_up_strace),
        fails_at(StraceEnvironment, "update_environment"),
        patch.object(
            DockerComposeEnvironment, "generate_environment_services", generate
        ),
    ):
        manager, heard = run("a test", execution=("strace",))

    (event,) = heard.of(FAILED)
    assert event.environment_name == ("StraceEnvironment" if tells else COMPOSE)
    assert (event.error_message, event.error_details) == (
        ERROR,
        {"error_type": "OSError"},
    )
    folder = manager.test_cases[0].test_experiment_dir
    assert len(rows(folder, "error_events.jsonl", FAILED)) == 1


def test_a_failure_that_replaces_a_told_one_is_told_too(run):
    """What strace told is not what ended the set-up of the network environment."""

    def generate(environment, **_given):
        (strace,) = environment.execution_environment
        strace.notify_environment_setup_completed(False, {"error": "strace is missing"})
        raise OSError(ERROR)

    with patch.object(
        DockerComposeEnvironment, "generate_environment_services", generate
    ):
        _manager, heard = run("a test", execution=("strace",))

    told = [event.error_message for event in heard.of(FAILED)]
    assert told == ["strace is missing", ERROR]


class Untold(OSError):
    """An error whose text cannot be made."""

    def __str__(self):
        """Raise, as a faulty error class does."""
        raise RuntimeError("no text")


@pytest.mark.parametrize("step", STEPS)
def test_an_error_without_a_text_is_told_by_its_class(run, step):
    """One event and one row tell it, whichever step met it."""
    owner, name, teller = STEPS[step]

    with fails_at(owner, name, Untold()):
        manager, heard = run("a test")

    (event,) = heard.of(FAILED)
    assert teller in event.entity_id
    assert (event.error_message, event.error_details) == (
        "Untold",
        {"error_type": "Untold"},
    )
    folder = manager.test_cases[0].test_experiment_dir
    assert len(rows(folder, "error_events.jsonl", FAILED)) == 1


@pytest.mark.parametrize("broken", ["the environment's", "every"])
def test_an_event_that_cannot_be_sent_hides_no_error(run, broken):
    """The set-up still ends with its own error, and cleans up."""
    real_send = EnvironmentEventEmitter.emit_environment_setup_failed
    process = MagicMock()
    process.poll.return_value = None

    def prepare(environment):
        environment.processes.append(process)
        raise OSError(ERROR)

    def send(emitter, **event):
        if broken == "every" or event["environment_name"] == COMPOSE:
            raise RuntimeError("no event")
        real_send(emitter, **event)

    with (
        patch.object(DockerComposeEnvironment, "prepare_environment", prepare),
        patch.object(EnvironmentEventEmitter, "emit_environment_setup_failed", send),
    ):
        manager, _heard = run("a test")

    folder = manager.test_cases[0].test_experiment_dir
    (failed,) = rows(folder, "error_events.jsonl", "test.failed")
    assert failed["error_message"] == ERROR
    process.terminate.assert_called_once_with()
    told = rows(folder, "error_events.jsonl", FAILED)
    assert [row["error_message"] for row in told] == (
        [] if broken == "every" else [ERROR]
    )


def test_a_test_without_a_network_environment_is_told_as_failed():
    """The section that is missing is what ended the set-up."""
    case = EnvironmentManagementMixin()
    case.logger, emitter = MagicMock(), MagicMock()
    case.emitter_registry = SimpleNamespace(environment_emitter=emitter)
    case.test_name, case.test_config = "0_a", SimpleNamespace(network_environment=None)
    case.environment_plugin_manager = []

    with pytest.raises(AttributeError, match="has no attribute 'type'"):
        case.setup_environment()

    (sent,) = emitter.emit_environment_setup_failed.call_args_list
    assert sent.kwargs["environment_id"] == "unknown_0_a"
    assert sent.kwargs["error_type"] == "AttributeError"


def test_no_file_or_event_holds_a_secret_of_the_error(run):
    """The masks that a container's log goes through read the error's text."""
    secret = "hunter2hunter2"
    error = RuntimeError(f"docker refused: -e DB_PASSWORD={secret} server")

    with fails_at(DockerComposeEnvironment, "prepare_environment", error):
        manager, heard = run("a test")

    (event,) = heard.of(FAILED)
    assert event.error_message.startswith("docker refused: -e DB_PASSWORD=")
    assert event.error_message.endswith(" server")
    folder = manager.test_cases[0].test_experiment_dir
    stored = rows(folder, "error_events.jsonl", FAILED) + [
        event.data for event in heard.events
    ]
    assert secret not in json.dumps(stored, default=str)
    (line,) = [text for text in event_log(manager) if "nvironment setup f" in text]
    assert "docker refused" in line and secret not in line


@pytest.fixture
def compose(tmp_path, real_experiment_manager):
    """Return a Docker Compose environment to tear down, and what it is heard of."""
    events = real_experiment_manager.event_manager
    environment = DockerComposeEnvironment(
        DockerComposeConfig(),
        str(tmp_path / "out"),
        "network_environment",
        "docker_compose",
        events,
    )
    (tmp_path / "out").mkdir()
    environment.initialize(None, tmp_path / "out", events, None)
    environment.services_managers = []
    environment.output_manager = MagicMock()
    environment.lifecycle_manager = MagicMock(teardown_error=None)
    Path(environment.rendered_services_network_config_file_path).touch()
    heard = Heard()
    events.register_observer(heard)
    yield environment, heard
    real_experiment_manager.cleanup()


class Execution(EnvironmentPluginEventMixin):
    """An execution environment that is only its events."""

    env_type, env_sub_type = "execution_environment", "strace"

    def __init__(self, events):
        """Send events through the event manager."""
        self.event_emitter = EnvironmentEventEmitter(events)


def test_a_second_set_up_that_fails_alike_is_told_again(compose):
    """What strace told of the first set-up says nothing about the second."""
    environment, heard = compose
    strace = Execution(environment.event_manager)
    told = iter([False, True])

    def prepare():
        strace.notify_environment_setup_started()
        works = next(told)
        strace.notify_environment_setup_completed(works, {"error": ERROR})
        raise OSError(ERROR)

    with patch.object(environment, "prepare_environment", prepare):
        for _ in range(2):
            with pytest.raises(OSError, match=ERROR):
                environment.setup_environment(
                    services_managers=[],
                    test_config=SimpleNamespace(name="a test"),
                    global_config=None,
                    timestamp="now",
                    plugin_manager=None,
                    execution_environment=[strace],
                )

    tellers = [event.environment_name for event in heard.of(FAILED)]
    assert tellers == ["Execution", COMPOSE]


def down_fails(environment, text="down failed"):
    """Make ``docker compose down`` fail: its error is kept, then raised."""
    manager = environment.lifecycle_manager

    def teardown():
        manager.teardown_error = text
        raise RuntimeError(text)

    manager.teardown_services.side_effect = teardown


class Case(EnvironmentManagementMixin):
    """A test case that is only its environments."""

    def __init__(self, events, *environments):
        """Keep the environments, and send events through the event manager."""
        self.logger = MagicMock()
        self.environment_plugin_manager = list(environments)
        self.execution_environment_plugins = list(environments[1:])
        self.emitter_registry = SimpleNamespace(
            environment_emitter=EnvironmentEventEmitter(events)
        )
        self.test_name = "0_first"
        self.test_config = SimpleNamespace(name="first")
        self.teardown_services = MagicMock()


ENDS = [f"environment.{end}" for end in ("teardown_completed", "destroyed")]
TEARDOWN_FAILED = "environment.teardown_failed"


@pytest.mark.parametrize("early", [False, True], ids=["completed", "early"])
def test_a_teardown_says_why_it_began_and_that_it_completed(compose, early):
    """The control of the failed ones, with the reason of each."""
    environment, heard = compose
    if early:
        environment.request_early_termination("a service died")
    case = Case(environment.event_manager, environment)

    case.teardown_environment()

    (started,) = heard.of("environment.teardown_started")
    reason = "early_termination" if early else "test_completed"
    assert started.data == {"teardown_reason": reason}
    assert heard.of(TEARDOWN_FAILED) == []
    ends = [(e.get_type(), e.environment_name) for e in heard.of(*ENDS)]
    assert ends == [(ENDS[0], COMPOSE), (ENDS[0], "0_first"), (ENDS[1], "0_first")]
    assert environment.teardown_error is None
    case.logger.info.assert_called_with("Environment teardown completed")


@pytest.mark.parametrize(
    "case, message, details",
    [
        ("down", "down failed", {"partial_cleanup": False}),
        (
            "processes",
            "process kept",
            {"error_type": "OSError", "partial_cleanup": True},
        ),
        (
            "both",
            "down failed; process kept",
            {"error_type": "OSError", "partial_cleanup": False},
        ),
        (
            "registration",
            "no folder",
            {"error_type": "PermissionError", "partial_cleanup": False},
        ),
    ],
)
def test_a_failed_teardown_is_not_told_as_a_success(compose, case, message, details):
    """One event tells it, with every error met, and no event says it is gone."""
    environment, heard = compose
    if case in ("down", "both"):
        down_fails(environment)
    if case in ("processes", "both"):
        kept = MagicMock()
        kept.poll.side_effect = OSError("process kept")
        environment.processes.append(kept)
    if case == "registration":
        environment.output_manager.perform_final_output_registration.side_effect = (
            PermissionError("no folder")
        )
    test_case = Case(environment.event_manager, environment)

    test_case.teardown_environment()

    (failed,) = heard.of(TEARDOWN_FAILED)
    assert (failed.error_message, failed.error_details) == (message, details)
    assert heard.of(*ENDS) == []
    assert environment.teardown_complete is (case == "down")
    (record,) = test_case.teardown_failures
    assert record["error"] == message
    said = [call.args[0] for call in test_case.logger.info.call_args_list]
    assert "Environment teardown completed" not in said


@pytest.mark.parametrize(
    "other, message, details",
    [
        (
            {"teardown_environment": MagicMock(side_effect=OSError("no trace\nmore"))},
            "no trace",
            {"error_type": "OSError"},
        ),
        (
            {"teardown_environment": MagicMock(), "teardown_complete": False},
            "not completed",
            {},
        ),
    ],
    ids=["raises", "says so"],
)
def test_a_failed_teardown_that_sent_no_event_is_told_by_the_test_case(
    compose, other, message, details
):
    """The network environment's own teardown is told as the success it is."""
    environment, heard = compose

    Case(
        environment.event_manager, environment, SimpleNamespace(**other)
    ).teardown_environment()

    (failed,) = heard.of(TEARDOWN_FAILED)
    assert failed.environment_type == "SimpleNamespace"
    assert (failed.error_message, failed.error_details) == (message, details)
    assert [event.environment_name for event in heard.of(*ENDS)] == [COMPOSE]


def test_the_event_of_a_failed_teardown_holds_no_secret_of_the_error(compose):
    """The masks read this error's text as they read a failed set-up's."""
    environment, heard = compose
    secret = "hunter2hunter2"
    down_fails(environment, f"docker refused: -e DB_PASSWORD={secret} server")

    environment.teardown_environment()

    (failed,) = heard.of(TEARDOWN_FAILED)
    assert failed.error_message.startswith("docker refused: -e DB_PASSWORD=")
    assert failed.error_message.endswith(" server")
    assert secret not in json.dumps([e.data for e in heard.events], default=str)


def test_the_logs_name_a_teardown_and_the_reason_it_failed(compose, tmp_path):
    """The start names the environment, and the failure its reason."""
    environment, heard = compose
    down_fails(environment)
    logger = event_logger(tmp_path)
    environment.event_manager.register_observer(logger)

    environment.teardown_environment()

    logger.close()
    log = (tmp_path / "event.log").read_text(encoding="utf-8")
    assert f"Environment teardown failed: {COMPOSE} - down failed" in log
    observer = ExperimentObserver(log_level="DEBUG")
    observer.logger = MagicMock()
    (started,) = heard.of("environment.teardown_started")
    assert observer.on_event(started) is True
    observer.logger.info.assert_called_once_with(
        "Environment teardown started: %s", "DockerComposeEnvironment"
    )
    observer.logger.debug.assert_called_with("  reason: test_completed")


class Plugin(DockerComposeEnvironment):
    """An environment whose notifiers are called with a caller's own details."""

    def __init__(self):
        """Have only what the notifiers read."""
        self.env_type, self.env_sub_type = "network_environment", "docker_compose"
        self.sent = []
        self.event_emitter = EnvironmentEventEmitter(
            SimpleNamespace(notify=self.sent.append)
        )


@pytest.mark.parametrize(
    "notify", ["notify_environment_setup_completed", "notify_environment_teardown"]
)
@pytest.mark.parametrize(
    "given, message, details",
    [
        ({"error": "a"}, "a", {}),
        (
            {"error_message": "b", "error_type": "OSError"},
            "b",
            {"error_type": "OSError"},
        ),
        ({"error": "a", "error_message": "b"}, "b", {}),
        ({"error": ""}, "", {}),
        ({"error": OSError("c")}, "c", {}),
        ({}, None, {}),
        (None, None, {}),
    ],
    ids=str,
)
def test_the_notifiers_pass_on_the_error_they_are_given(
    notify, given, message, details
):
    """Without a text, the event says only what failed."""
    plugin = Plugin()

    getattr(plugin, notify)(success=False, details=given)

    event = plugin.sent[-1]
    step = "setup" if "setup" in notify else "teardown"
    default = f"Environment {step} failed"
    assert event.get_type() == f"environment.{step}_failed"
    assert event.error_message == (default if message is None else message)
    assert event.error_details == details


@pytest.mark.parametrize("details", [None, {}, {"reason": None}, {"reason": "asked"}])
def test_a_teardown_without_a_reason_began_as_the_test_completed(details):
    """A caller without details raises nothing."""
    plugin = Plugin()

    plugin.notify_environment_event("environment_teardown_started", details)

    (event,) = plugin.sent
    given = (details or {}).get("reason")
    assert event.teardown_reason == (given or "test_completed")

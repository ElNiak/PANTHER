"""A Docker Compose environment stops its monitor when the run ends.

The environment subscribes to the run's end events, ``experiment.completed``
and ``experiment.failed``. Either one stops the environment's live background
monitor and unsubscribes the environment from the event manager; a test's own
end event, and ``experiment.finished_early``, leave the monitor running.
Teardown also unsubscribes the environment, right after it stops the monitor
and before the compose teardown, from the event manager the environment
registered with, so a torn-down environment hears no later event. A real event
manager and a real environment run; the monitor is a stand-in that counts its
stops, and Docker is never called.
"""

from unittest.mock import MagicMock

import pytest

from panther.core.events.experiment.events import (
    ExperimentCompletedEvent,
    ExperimentFailedEvent,
    ExperimentFinishedEarlyEvent,
)
from panther.core.events.test.events import TestCompletedEvent, TestFailedEvent
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)


class StubMonitor:
    """A background monitor that counts its stops."""

    def __init__(self):
        self.stops = 0

    def stop_monitoring(self):
        self.stops += 1


def is_subscribed(events, environment):
    """Whether the event manager holds the environment as an observer.

    Args:
        events: The event manager.
        environment: The environment looked for.

    Returns:
        True when any event type, or the global list, holds the environment.
    """
    by_type = any(
        observer is environment
        for observers in events.observers.values()
        for _, observer in observers
    )
    global_ = any(observer is environment for _, observer in events.global_observers)
    return by_type or global_


@pytest.fixture
def events():
    """A fresh process-wide event manager, reset again afterwards."""
    EventManager.reset_instance()
    manager = EventManager.get_instance()
    yield manager
    EventManager.reset_instance()


@pytest.fixture
def environment(events, tmp_path):
    """A Docker Compose environment on the event manager, with a live monitor.

    Returns:
        The environment and its stand-in monitor.
    """
    env = DockerComposeEnvironment(
        env_config_to_test=MagicMock(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.execute_command = MagicMock()
    env.execute_docker_command = MagicMock()
    monitor = StubMonitor()
    env.background_monitor = monitor
    return env, monitor


def test_a_run_failed_event_stops_a_live_monitor(events, environment):
    env, monitor = environment
    assert is_subscribed(events, env)

    events.notify(
        ExperimentFailedEvent(
            "global", error_message="interrupted", error_type="KeyboardInterrupt"
        )
    )

    assert monitor.stops == 1
    assert env.background_monitor is None
    assert not is_subscribed(events, env)


def test_a_run_completed_event_stops_a_live_monitor(events, environment):
    env, monitor = environment
    assert is_subscribed(events, env)

    events.notify(ExperimentCompletedEvent("global", summary={"total": 1}))

    assert monitor.stops == 1
    assert env.background_monitor is None
    assert not is_subscribed(events, env)


def test_a_test_completed_event_leaves_the_monitor_running(events, environment):
    env, monitor = environment

    env.on_event(TestCompletedEvent("t"))
    env.on_event(TestFailedEvent("t", error_message="boom"))

    assert monitor.stops == 0
    assert env.background_monitor is monitor
    assert is_subscribed(events, env)


def test_a_run_finished_early_event_leaves_the_monitor_running(events, environment):
    env, monitor = environment

    events.notify(ExperimentFinishedEarlyEvent("global", reason="critical error"))

    assert monitor.stops == 0
    assert env.background_monitor is monitor
    assert is_subscribed(events, env)


def test_a_teardown_whose_compose_path_check_raises_still_unsubscribes(
    events, environment
):
    env, monitor = environment
    env.services_managers = []
    env.output_manager = MagicMock()
    # The compose file's path was never set: the path check before the compose
    # teardown raises TypeError, after the monitor stop and the unsubscription
    env.rendered_services_network_config_file_path = None

    env.teardown_environment()

    assert monitor.stops == 1
    assert not is_subscribed(events, env)


def test_a_teardown_that_fails_before_the_monitor_stop_leaves_it_to_the_run_end(
    events, environment, tmp_path
):
    env, monitor = environment
    env.services_managers = []
    env.rendered_services_network_config_file_path = str(tmp_path / "absent.yml")
    env.output_manager = MagicMock()
    env.output_manager.perform_final_output_registration.side_effect = RuntimeError(
        "copy failed"
    )

    env.teardown_environment()

    assert monitor.stops == 0
    assert is_subscribed(events, env)

    events.notify(ExperimentCompletedEvent("global"))

    assert monitor.stops == 1
    assert not is_subscribed(events, env)


def test_teardown_unsubscribes_from_the_manager_the_environment_registered_with(
    events, environment, tmp_path
):
    env, monitor = environment
    env.services_managers = []
    env.rendered_services_network_config_file_path = str(tmp_path / "absent.yml")
    env.output_manager = MagicMock()
    # initialize() may hand the environment another event manager
    env.event_manager = MagicMock()

    env.teardown_environment()

    assert not is_subscribed(events, env)


def test_teardown_unsubscribes_the_environment(events, environment, tmp_path):
    env, monitor = environment
    # Without services and with no rendered compose file, the teardown runs to
    # its end: the final output registration and compose teardown have nothing
    # to do
    env.services_managers = []
    env.rendered_services_network_config_file_path = str(tmp_path / "absent.yml")
    env.output_manager = MagicMock()

    env.teardown_environment()

    assert env.teardown_complete is True
    assert monitor.stops == 1
    assert not is_subscribed(events, env)

    events.notify(ExperimentCompletedEvent("global"))

    assert monitor.stops == 1

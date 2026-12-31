"""A Docker Compose environment starts its monitor when its deployment completes.

The environment subscribes to ``environment.deployment_completed``. When the
event arrives, an environment that was set up starts one background monitor
over its services (an empty service list included), with its own network
environment settings, and a second event while that monitor runs starts no
other. An environment whose services were never set (its ``initialize()``
raised, so it was never set up) starts none and logs nothing at WARNING or
above. A real event manager and a real environment run; the background
monitor class is a mock, and Docker is never called.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest

from panther.core.events.environment.events import EnvironmentDeploymentCompletedEvent
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

MONITOR_CLASS = (
    "panther.plugins.environments.network_environment.docker_compose."
    "docker_compose.BackgroundServiceMonitor"
)


def deployment_completed():
    """A deployment completed event for one service.

    Returns:
        The event.
    """
    return EnvironmentDeploymentCompletedEvent(
        environment_id="docker_compose_t",
        environment_name="t",
        environment_type="docker_compose",
        success=True,
        deployed_services={"server": "running"},
        duration=1.0,
    )


@pytest.fixture
def events():
    """A fresh process-wide event manager, reset again afterwards."""
    EventManager.reset_instance()
    manager = EventManager.get_instance()
    yield manager
    EventManager.reset_instance()


@pytest.fixture
def environment(events, tmp_path):
    """A Docker Compose environment on the event manager, with no monitor yet.

    Returns:
        The environment.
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
    env.config = MagicMock()
    return env


def test_a_deployment_completed_event_starts_one_monitor(events, environment):
    server = MagicMock()
    server.service_name = "server"
    server.is_tester.return_value = False
    environment.services_managers = [server]

    with patch(MONITOR_CLASS) as monitor_class:
        events.notify(deployment_completed())

    monitor_class.assert_called_once()
    kwargs = monitor_class.call_args.kwargs
    assert kwargs["services"] == ["server"]
    assert kwargs["testers"] == []
    assert kwargs["docker_compose_env"] is environment
    assert kwargs["config"] is environment.config.network_environment
    monitor_class.return_value.start_monitoring.assert_called_once_with()
    assert environment.background_monitor is monitor_class.return_value


def test_an_environment_set_up_with_no_services_starts_a_monitor_over_none(
    events, environment
):
    """Only services that were never set stop the monitor; an empty list does not."""
    environment.services_managers = []

    with patch(MONITOR_CLASS) as monitor_class:
        events.notify(deployment_completed())

    monitor_class.assert_called_once()
    assert monitor_class.call_args.kwargs["services"] == []
    monitor_class.return_value.start_monitoring.assert_called_once_with()


def test_a_second_deployment_completed_event_starts_no_second_monitor(
    events, environment
):
    """While the environment's monitor runs, a later event leaves it alone.

    The second event is handed to the environment directly: the event manager
    would drop it as a duplicate of the first.
    """
    server = MagicMock()
    server.service_name = "server"
    server.is_tester.return_value = False
    environment.services_managers = [server]

    with patch(MONITOR_CLASS) as monitor_class:
        events.notify(deployment_completed())
        environment.on_event(deployment_completed())

    monitor_class.assert_called_once()
    monitor_class.return_value.start_monitoring.assert_called_once_with()
    assert environment.background_monitor is monitor_class.return_value


def test_an_environment_never_set_up_starts_no_monitor(environment, caplog):
    # A fresh environment has no services until it is set up
    assert environment.services_managers is None
    environment.logger.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.DEBUG)

    try:
        with patch(MONITOR_CLASS) as monitor_class:
            environment.on_event(deployment_completed())
    finally:
        environment.logger.removeHandler(caplog.handler)

    monitor_class.assert_not_called()
    assert getattr(environment, "background_monitor", None) is None
    assert [
        r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
    ] == []

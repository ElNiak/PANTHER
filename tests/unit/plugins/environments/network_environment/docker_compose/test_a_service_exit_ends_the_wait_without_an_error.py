"""A service's exit that ends the wait sends no environment error.

A tester's exit, or a planned exit in a test with no tester, completes the
test: the wait ends at once and the monitor logs why, but no
``early_termination`` environment error is sent, so the run is not marked as
finished early. A failure the monitor counts still ends the wait with that
error. A real Docker Compose environment and a real monitor run; Docker is
never called: a stand-in answers ``ps`` and ``inspect``.
"""

import time
from unittest.mock import MagicMock, Mock

import pytest

from panther.core.events.environment.events import EnvironmentErrorEvent
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.plugins.environments.config_schema import EnvironmentConfig
from panther.plugins.environments.network_environment.docker_compose.background_service_monitor import (  # noqa: E501
    BackgroundServiceMonitor,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)


class RecordingEventManager:
    """Keeps every event the environment sends, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)

    def register_observer(self, observer, event_types=None):
        pass


def containers(services, exited):
    """An ``execute_docker_command`` stand-in, one container per service.

    Each container is named after its service; ``ps`` matches its name filter
    exactly, so the legacy ``<network>_<service>_1`` name never runs.

    Args:
        services: The services, each with one container.
        exited: Service name -> exit code of each container that has exited;
            every other service's container runs.

    Returns:
        A callable with ``execute_docker_command``'s signature.
    """

    def run(docker_args, check=False, timeout=None):
        result = Mock()
        name = docker_args[-1].removeprefix("name=").strip("^$")
        if docker_args[0] == "ps":
            running = name in services and name not in exited
            result.stdout = "container_id\n" if running else ""
        else:
            result.stdout = f"exited {exited[name]}\n" if name in exited else ""
        return result

    return run


def watch_until_the_wait_ends(
    tmp_path, services, testers, exited, failure_threshold_count=3
):
    """Run a real monitor over a real environment until the wait ends.

    Args:
        tmp_path: The environment's output folder.
        services: The services the monitor watches.
        testers: The services that are testers.
        exited: Service name -> exit code of each container that has exited.
        failure_threshold_count: Failed checks before a service has failed.

    Returns:
        The environment, the monitor's logger double, and the environment errors
        the environment sent while the monitor ran.
    """
    events = RecordingEventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=MagicMock(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.network_name = "exit-net"
    env.test_config = Mock(continue_on_failure=False)
    env.execute_docker_command = Mock(side_effect=containers(services, exited))
    config = Mock(spec=EnvironmentConfig)
    config.monitoring_interval_seconds = 0.05
    config.failure_threshold_count = failure_threshold_count
    config.critical_services = []
    config.allow_partial_deployment = False
    monitor = BackgroundServiceMonitor(env, services, config, testers=testers)
    monitor.logger = Mock()
    events.events.clear()
    monitor.start_monitoring()
    try:
        deadline = time.monotonic() + 5
        while not env.should_terminate_early() and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        monitor.stop_monitoring()
    errors = [e for e in events.events if isinstance(e, EnvironmentErrorEvent)]
    return env, monitor.logger, errors


def info_lines_naming(logger, service):
    """The INFO lines logged that name a service."""
    return [
        call.args[0] for call in logger.info.call_args_list if service in call.args[0]
    ]


@pytest.mark.parametrize("exit_code", [0, 1, 124])
def test_a_testers_exit_ends_the_wait_and_sends_no_error(tmp_path, exit_code):
    env, logger, errors = watch_until_the_wait_ends(
        tmp_path, ["ivy_client", "server"], ["ivy_client"], {"ivy_client": exit_code}
    )

    assert env.should_terminate_early() is True
    assert errors == []
    assert (
        f"Tester 'ivy_client' exited (code {exit_code}): ending the wait"
        in info_lines_naming(logger, "ivy_client")
    )


@pytest.mark.parametrize("exit_code", [0, 124])
def test_without_a_tester_a_planned_exit_ends_the_wait_and_sends_no_error(
    tmp_path, exit_code
):
    env, logger, errors = watch_until_the_wait_ends(
        tmp_path, ["client", "server"], [], {"client": exit_code}
    )

    assert env.should_terminate_early() is True
    assert errors == []
    assert f"Service 'client' exited (code {exit_code}): ending the wait" in (
        info_lines_naming(logger, "client")
    )


def test_a_failure_still_ends_the_wait_with_an_environment_error(tmp_path):
    env, _, errors = watch_until_the_wait_ends(
        tmp_path,
        ["ivy_client", "server"],
        ["ivy_client"],
        {"server": 1},
        failure_threshold_count=1,
    )

    assert env.should_terminate_early() is True
    assert [e.error_type for e in errors] == ["early_termination"]
    assert "Service 'server'" in errors[0].error_message


def test_a_testers_exit_leaves_the_run_not_finished_early(tmp_path):
    env, _, errors = watch_until_the_wait_ends(
        tmp_path, ["ivy_client", "server"], ["ivy_client"], {"ivy_client": 0}
    )
    observer = ExperimentObserver(
        name="normal-end", track_timing=False, track_steps=False
    )

    for event in errors:
        observer.on_event(event)

    assert env.should_terminate_early() is True
    assert observer.get_experiment_status()["experiment_finished_early"] is False

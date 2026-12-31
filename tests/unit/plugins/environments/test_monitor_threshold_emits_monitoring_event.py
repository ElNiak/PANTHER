"""A monitor emits one monitoring event when its failures reach the threshold."""

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import Mock

from panther.core.events.environment.emitter import EnvironmentEventEmitter
from panther.core.events.environment.events import EnvironmentMonitoringEvent
from panther.plugins.environments.config_schema import EnvironmentConfig
from panther.plugins.environments.network_environment.base_environment_monitor import (
    BaseEnvironmentMonitor,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (  # noqa: E501
    LocalhostSingleContainerEnvironment,
    SingleContainerMonitor,
)


class RecordingEventManager:
    """Event manager stand-in that keeps every event it is given."""

    def __init__(self) -> None:
        self.events: List[Any] = []

    def notify(self, event: Any) -> bool:
        self.events.append(event)
        return True

    def monitoring_events(self) -> List[EnvironmentMonitoringEvent]:
        return [e for e in self.events if isinstance(e, EnvironmentMonitoringEvent)]


class FailingCheckMonitor(BaseEnvironmentMonitor):
    """Monitor whose failed checks the test reports one at a time.

    Only the base failure handling raises the shared failure count, by one
    for each failed check.
    """

    def __init__(self, environment, config, terminate: bool = False) -> None:
        super().__init__(environment, config, Mock())
        self.terminate = terminate

    def record_failed_check(self, reason: str) -> None:
        self._handle_failure(reason)

    def _check_health(self) -> None:
        pass

    def _get_monitor_name(self) -> str:
        return "Stub-monitor"

    def _should_terminate(self) -> bool:
        return self.terminate

    def _get_termination_details(self) -> Dict[str, Any]:
        return {}


def _config(threshold: int) -> Mock:
    config = Mock(spec=EnvironmentConfig)
    config.monitoring_interval_seconds = 0.01
    config.failure_threshold_count = threshold
    return config


def _environment(event_manager: RecordingEventManager) -> SimpleNamespace:
    return SimpleNamespace(
        event_emitter=EnvironmentEventEmitter(event_manager),
        env_type="network_environment",
        env_sub_type="docker_compose",
        env_name="compose-env",
        request_early_termination=Mock(),
    )


def test_only_the_check_reaching_the_threshold_emits():
    manager = RecordingEventManager()
    monitor = FailingCheckMonitor(_environment(manager), _config(threshold=3))

    monitor.record_failed_check("service down")
    monitor.record_failed_check("service down")
    assert manager.monitoring_events() == []

    monitor.record_failed_check("service still down")
    monitor.record_failed_check("service still down")
    monitor.record_failed_check("service still down")

    events = manager.monitoring_events()
    assert len(events) == 1
    event = events[0]
    assert event.get_type() == "environment.monitoring"
    assert event.metric_name == "monitor_failures"
    assert event.metric_value == 3
    assert event.additional_metrics == {
        "threshold": 3,
        "reason": "service still down",
    }
    assert event.environment_type == "network_environment_docker_compose"
    assert event.environment_name == "compose-env"
    assert event.entity_id == "network_environment_docker_compose_compose-env"


def test_a_new_monitoring_session_emits_again():
    manager = RecordingEventManager()
    monitor = FailingCheckMonitor(_environment(manager), _config(threshold=1))

    monitor.record_failed_check("first session")
    monitor.record_failed_check("first session")
    assert len(manager.monitoring_events()) == 1

    monitor.start_monitoring()
    monitor.stop_monitoring()
    monitor.record_failed_check("second session")

    events = manager.monitoring_events()
    assert len(events) == 2
    assert events[1].additional_metrics["reason"] == "second session"


def test_an_environment_without_emitter_still_terminates():
    environment = SimpleNamespace(request_early_termination=Mock())
    monitor = FailingCheckMonitor(environment, _config(threshold=1), terminate=True)

    monitor.record_failed_check("container exited")

    environment.request_early_termination.assert_called_once()


def test_an_exited_localhost_container_emits_once():
    manager = RecordingEventManager()
    env = Mock(spec=LocalhostSingleContainerEnvironment)
    env.logger = Mock()
    env.event_emitter = EnvironmentEventEmitter(manager)
    env.env_type = "network_environment"
    env.env_sub_type = "localhost_single_container"
    env.env_name = "localhost-env"
    env.request_early_termination = Mock()

    def docker(docker_args, check=False):
        if docker_args[:2] == ["ps", "-a"]:
            return SimpleNamespace(stdout="Exited (1) 2 seconds ago", stderr="")
        return SimpleNamespace(stdout="", stderr="")

    env.execute_docker_command = Mock(side_effect=docker)
    monitor = SingleContainerMonitor(env, "tester", _config(threshold=2))

    monitor.start_monitoring()
    thread = monitor.monitor_thread
    try:
        thread.join(timeout=5)
        assert not thread.is_alive()
    finally:
        monitor.stop_monitoring()

    env.request_early_termination.assert_called_once()
    events = manager.monitoring_events()
    assert len(events) == 1
    assert events[0].additional_metrics["threshold"] == 2
    assert events[0].additional_metrics["reason"] == (
        "Container 'tester' failed 2 times"
    )
    assert events[0].environment_name == "localhost-env"

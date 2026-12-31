"""A network environment's initialization is reported completed, with its duration."""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.events.environment.events import (
    EnvironmentInitializationCompletedEvent,
    EnvironmentInitializationStartedEvent,
)
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)


class RecordingEventManager:
    """Keeps every event the emitters send, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)

    def register_observer(self, observer, event_types=None):
        pass


class PluginManagerStub:
    """Hands back the network environment the test built."""

    def __init__(self, plugin):
        self.plugin = plugin

    def create_environment_manager(self, **kwargs):
        return self.plugin


class CaseHost(EnvironmentManagementMixin):
    """The real environment mixin, with the attributes its setup reads."""

    def __init__(self, event_manager, plugin_manager, experiment_dir):
        self.logger = logging.getLogger("environment-initialized-test")
        self.test_name = "init_case"
        self.test_config = SimpleNamespace(
            name="init_case",
            network_environment=SimpleNamespace(type="docker_compose"),
            execution_environment=[],
        )
        self.test_experiment_dir = experiment_dir
        self.global_config = None
        self.event_manager = event_manager
        self.emitter_registry = EmitterRegistry(event_manager)
        self.plugin_manager = plugin_manager
        self.service_managers = []
        self.environment_plugin_manager = []
        self.execution_environment_plugins = []


def build(tmp_path: Path):
    """A test case whose network environment is a real Docker Compose one.

    The environment and the test case share one event manager, as the plugin
    manager builds it in a run.
    """
    events = RecordingEventManager()
    plugin = DockerComposeEnvironment(
        env_config_to_test=MagicMock(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    host = CaseHost(events, PluginManagerStub(plugin), str(tmp_path))
    return host, events


def test_initialization_completed_follows_started_with_its_id_and_duration(tmp_path):
    host, events = build(tmp_path)

    host._setup_network_environment(host.test_config.network_environment)

    kinds = [type(e) for e in events.events]
    assert kinds.count(EnvironmentInitializationStartedEvent) == 1
    assert kinds.count(EnvironmentInitializationCompletedEvent) == 1
    started_at = kinds.index(EnvironmentInitializationStartedEvent)
    completed_at = kinds.index(EnvironmentInitializationCompletedEvent)
    assert completed_at > started_at

    started = events.events[started_at]
    completed = events.events[completed_at]
    assert completed.get_type() == "environment.initialization_completed"
    assert completed.entity_id == started.entity_id == "docker_compose_init_case"
    assert completed.environment_name == started.environment_name == "init_case"
    assert completed.environment_type == started.environment_type
    assert completed.duration > 0
    assert completed.data["duration"] == completed.duration

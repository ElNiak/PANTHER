"""The environment destroyed event carries the cleanup summary its caller sends."""

import logging
from types import SimpleNamespace

from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.events.environment.emitter import EnvironmentEventEmitter
from panther.core.events.environment.events import EnvironmentDestroyedEvent
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin


class RecordingEventManager:
    """Keeps every event the emitters send, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)


def test_the_emitter_passes_the_cleanup_summary_as_cleanup_details():
    events = RecordingEventManager()
    emitter = EnvironmentEventEmitter(events)

    emitter.emit_environment_destroyed(
        environment_id="DockerComposeEnvironment_t",
        environment_name="t",
        environment_type="DockerComposeEnvironment",
        cleanup_summary={"test_name": "t"},
    )
    emitter.emit_environment_destroyed(
        environment_id="DockerComposeEnvironment_u",
        environment_name="u",
        environment_type="DockerComposeEnvironment",
    )

    with_summary, without_summary = events.events
    assert type(with_summary) is EnvironmentDestroyedEvent
    assert with_summary.cleanup_details == {"test_name": "t"}
    assert with_summary.data["cleanup_details"] == {"test_name": "t"}
    assert without_summary.cleanup_details == {}


class NetworkEnvironmentStub:
    """A network environment whose teardown completes."""

    teardown_complete = False

    def teardown_environment(self):
        self.teardown_complete = True


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes their teardown reads."""

    def __init__(self, event_manager):
        self.logger = logging.getLogger("environment-destroyed-test")
        self.test_name = "destroyed_case"
        self.test_config = SimpleNamespace(name="destroyed_case_config")
        self.emitter_registry = EmitterRegistry(event_manager)
        self.service_managers = []
        self.environment_plugin_manager = [NetworkEnvironmentStub()]
        self.execution_environment_plugins = []


def test_a_test_case_teardown_reports_its_test_in_the_destroyed_event():
    events = RecordingEventManager()

    CaseHost(events).teardown_environment()

    destroyed = [e for e in events.events if isinstance(e, EnvironmentDestroyedEvent)]
    assert len(destroyed) == 1
    assert destroyed[0].entity_id == "NetworkEnvironmentStub_destroyed_case"
    assert destroyed[0].cleanup_details == {"test_name": "destroyed_case_config"}

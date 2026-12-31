"""Tearing down a test environment stops each service once and reports it destroyed.

Each stopped event carries an exit code only when the service's container state
was read; otherwise it carries none and names the stop itself.
"""

import logging
from types import SimpleNamespace

from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import (
    ServiceDestroyedEvent,
    ServiceErrorEvent,
    ServiceEvent,
    ServiceStoppedEvent,
)
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.services.service_event_mixin import ServiceManagerEventMixin
from panther.plugins.services.services_interface import IServiceManager


class RecordingEventManager:
    """Keeps every event the emitters send, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)


class StandInManager(ServiceManagerEventMixin, IServiceManager):
    """A service manager with the real stop() and event mixin, and no templates.

    IServiceManager.__init__ needs a plugin directory and a full service
    config; stop() and its events read only what IPlugin.__init__ and this
    constructor set.
    """

    def __init__(self, event_manager, service_name, stop_error=None):
        IPlugin.__init__(self)
        self.service_name = service_name
        self.implementation_name = "picoquic"
        self.service_type = "iut"
        self.event_emitter = ServiceEventEmitter(event_manager)
        self.stop_error = stop_error

    def _do_stop(self):
        if self.stop_error:
            raise self.stop_error
        return True


class NetworkEnvironmentStub:
    """Records that the network environment was torn down."""

    teardown_complete = False

    def __init__(self, event_manager):
        self.event_manager = event_manager

    def teardown_environment(self):
        self.event_manager.events.append("network_environment_torn_down")
        self.teardown_complete = True


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes their teardown reads."""

    def __init__(self, event_manager, service_managers):
        self.logger = logging.getLogger("service-teardown-test")
        self.test_name = "teardown_case"
        self.test_config = SimpleNamespace(name="teardown_case")
        self.emitter_registry = EmitterRegistry(event_manager)
        self.service_managers = service_managers
        self.environment_plugin_manager = [NetworkEnvironmentStub(event_manager)]
        self.execution_environment_plugins = []


def build(stop_errors=None):
    events = RecordingEventManager()
    stop_errors = stop_errors or {}
    managers = [
        StandInManager(events, name, stop_errors.get(name))
        for name in ("server", "client")
    ]
    return CaseHost(events, managers), events


def service_events(events):
    return [e for e in events.events if isinstance(e, ServiceEvent)]


def test_each_service_is_stopped_once_then_destroyed_with_the_same_id():
    host, events = build()

    host.teardown_environment()

    recorded = service_events(events)
    assert [type(e) for e in recorded] == [
        ServiceStoppedEvent,
        ServiceDestroyedEvent,
        ServiceStoppedEvent,
        ServiceDestroyedEvent,
    ]
    stopped = [e for e in recorded if isinstance(e, ServiceStoppedEvent)]
    destroyed = [e for e in recorded if isinstance(e, ServiceDestroyedEvent)]
    # No container state was read, so no exit code is reported
    assert [e.data["exit_code"] for e in stopped] == [None, None]
    assert [e.data["reason"] for e in stopped] == ["Stopped at teardown"] * 2
    assert [e.entity_id for e in destroyed] == [e.entity_id for e in stopped]
    assert [e.data["cleanup_details"] for e in destroyed] == [
        {"test_case": "teardown_case"},
        {"test_case": "teardown_case"},
    ]


def test_services_stop_after_the_network_environment_and_before_its_events():
    host, events = build()

    host.teardown_environment()

    kinds = [e if isinstance(e, str) else type(e).__name__ for e in events.events]
    assert kinds[0] == "network_environment_torn_down"
    assert kinds[-2:] == [
        "EnvironmentTeardownCompletedEvent",
        "EnvironmentDestroyedEvent",
    ]
    assert kinds[1:-2] == [
        "ServiceStoppedEvent",
        "ServiceDestroyedEvent",
        "ServiceStoppedEvent",
        "ServiceDestroyedEvent",
    ]


def test_a_second_teardown_sends_nothing():
    host, events = build()
    host.teardown_environment()
    events.events.clear()

    host.teardown_environment()

    assert events.events == []


def test_a_failing_stop_is_reported_and_the_other_service_still_stops():
    host, events = build({"server": RuntimeError("container still running")})

    host.teardown_environment()

    recorded = service_events(events)
    assert [type(e) for e in recorded] == [
        ServiceStoppedEvent,
        ServiceErrorEvent,
        ServiceStoppedEvent,
        ServiceDestroyedEvent,
    ]
    failed_stop, error, client_stop, client_destroyed = recorded
    assert failed_stop.data["exit_code"] is None
    assert failed_stop.data["reason"] == "Stop failed (RuntimeError)"
    assert error.data["error_type"] == "stop_failed"
    assert error.entity_id == failed_stop.entity_id
    assert client_stop.data["exit_code"] is None
    assert client_destroyed.entity_id == client_stop.entity_id
    assert type(events.events[-1]).__name__ == "EnvironmentDestroyedEvent"


def test_each_stopped_event_reports_the_recorded_container_state():
    host, events = build()
    server, client = host.service_managers
    server.record_container_state("exited", 3)
    client.record_container_state("running", 0)

    host.teardown_environment()

    stopped = [e for e in service_events(events) if isinstance(e, ServiceStoppedEvent)]
    assert [(e.data["exit_code"], e.data["reason"]) for e in stopped] == [
        (3, "Container exited with code 3"),
        (None, "Container still running at teardown"),
    ]


def test_a_failing_stop_keeps_its_reason_and_the_read_code():
    host, events = build({"server": RuntimeError("x")})
    server = host.service_managers[0]
    server.record_container_state("exited", 3)

    host.teardown_environment()

    failed_stop, error = service_events(events)[:2]
    assert isinstance(failed_stop, ServiceStoppedEvent)
    assert failed_stop.data["exit_code"] == 3
    assert failed_stop.data["reason"] == "Stop failed (RuntimeError)"
    # The stop_failed error event's details are not given the container's code
    assert isinstance(error, ServiceErrorEvent)
    assert error.data["error_details"] == {
        "implementation": "picoquic",
        "exception_type": "RuntimeError",
    }


class DeliveredEvents:
    """An observer that keeps every event the EventManager delivers to it."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


def test_two_services_of_one_class_each_reach_the_observers():
    # A real EventManager drops an event whose content repeats an earlier one, so
    # the two services' events must differ by the service they name. The
    # package's autouse fixture resets the singleton again after the test.
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    observer = DeliveredEvents()
    event_manager.register_observer(observer)
    managers = [StandInManager(event_manager, name) for name in ("server", "client")]
    host = CaseHost(event_manager, managers)
    host.environment_plugin_manager = []

    host.teardown_environment()

    delivered = [
        e
        for e in observer.events
        if isinstance(e, (ServiceStoppedEvent, ServiceDestroyedEvent))
    ]
    assert [(type(e).__name__, e.data["service_name"]) for e in delivered] == [
        ("ServiceStoppedEvent", "server"),
        ("ServiceDestroyedEvent", "server"),
        ("ServiceStoppedEvent", "client"),
        ("ServiceDestroyedEvent", "client"),
    ]
    assert [e.entity_id for e in delivered] == [
        "iut_picoquic_server",
        "iut_picoquic_server",
        "iut_picoquic_client",
        "iut_picoquic_client",
    ]

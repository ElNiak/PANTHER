"""A service's preparation-started event names its step and the test it runs in."""

from unittest.mock import MagicMock, patch

import pytest
from docker.errors import DockerException

from panther.core.docker_builder.plugin_mixin.docker_operations_mixin import (
    DockerOperationError,
)
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import ServicePreparationStartedEvent
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.services.service_event_mixin import ServiceManagerEventMixin
from panther.plugins.services.services_interface import IServiceManager

# The docker_builder property imports DockerBuilder from its defining module.
LAZY_BUILDER = "panther.core.docker_builder.docker_builder.DockerBuilder"


class StandInManager(
    ServiceManagerDockerMixin, ServiceManagerEventMixin, IServiceManager
):
    """A service manager with the real prepare() and event mixin, and no templates.

    IServiceManager.__init__ needs a plugin directory and a full service
    config; prepare() and its events read only what IPlugin.__init__ and this
    constructor set.
    """

    def __init__(self, event_manager, service_name, test_name):
        IPlugin.__init__(self)
        self._docker_builder = None
        self._docker_prepared = False
        self.service_name = service_name
        self.implementation_name = "picoquic"
        self.service_type = "iut"
        self.global_config = None
        self.event_emitter = ServiceEventEmitter(event_manager)
        self.set_test_context(test_name)

    def handle_event(self, event):
        pass


class DeliveredEvents:
    """An observer that keeps every event the EventManager delivers to it."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


@pytest.fixture
def delivered():
    """A fresh EventManager and the observer that sees what it delivers.

    The package's autouse fixture resets the singleton again after the test.
    """
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    observer = DeliveredEvents()
    event_manager.register_observer(observer)
    return event_manager, observer


def preparation_events(observer):
    return [e for e in observer.events if isinstance(e, ServicePreparationStartedEvent)]


@pytest.fixture
def docker_unavailable():
    """A DockerBuilder whose daemon check fails, so prepare() fails at once."""
    instance = MagicMock(name="docker_builder")
    instance.is_docker_available.side_effect = DockerException("no daemon")
    docker_class = MagicMock(name="DockerBuilder")
    docker_class.get_instance.return_value = instance
    with patch(LAZY_BUILDER, docker_class):
        yield instance


def test_each_service_s_event_carries_the_operation_and_the_test(delivered):
    event_manager, observer = delivered
    managers = [
        StandInManager(event_manager, name, "t1") for name in ("server", "client")
    ]

    for manager in managers:
        manager.notify_service_event(
            "preparation_started",
            service_id="picoquic",
            service_name=manager.service_name,
            details={"operation": "docker_build", "test_case": "t1"},
        )

    events = preparation_events(observer)
    assert [e.entity_id for e in events] == [
        "iut_picoquic_server",
        "iut_picoquic_client",
    ]
    assert [e.data["preparation_steps"] for e in events] == [
        ["docker_build"],
        ["docker_build"],
    ]
    assert [e.data["test_case"] for e in events] == ["t1", "t1"]


def test_a_docker_preparation_reports_its_step_and_test(delivered, docker_unavailable):
    event_manager, observer = delivered
    manager = StandInManager(event_manager, "server", "t1")

    with pytest.raises(DockerOperationError):
        manager.prepare()

    (event,) = preparation_events(observer)
    assert event.data["preparation_steps"] == ["docker_build"]
    assert event.data["test_case"] == "t1"


def test_without_details_the_event_has_no_step_and_no_test(delivered):
    event_manager, observer = delivered
    manager = StandInManager(event_manager, "server", "t1")

    manager.notify_service_preparation_started()

    (event,) = preparation_events(observer)
    assert event.data["preparation_steps"] == []
    assert "test_case" not in event.data

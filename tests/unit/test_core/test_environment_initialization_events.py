"""A test case reports its network environment's initialization, and its failure.

An environment whose set-up ends once the plugin manager has returned it and
before the test case keeps it, whatever ended it, leaves the event manager.
"""

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.events.environment.emitter import EnvironmentEventEmitter
from panther.core.events.environment.events import (
    EnvironmentInitializationCompletedEvent,
    EnvironmentInitializationFailedEvent,
    EnvironmentInitializationStartedEvent,
    EnvironmentSetupCompletedEvent,
    EnvironmentSetupFailedEvent,
    EnvironmentSetupStartedEvent,
)
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.plugins.environments.network_environment.network_environment_interface import (  # noqa: E501
    INetworkEnvironment,
)

INITIALIZE = "network_plugin_initialize"


UNREGISTERED = "event_manager_unregister_observer"


class RecordingEventManager:
    """Keeps every event the emitters send, and each unregistering, in order.

    With ``fail_on``, sending an event of that class raises.
    """

    def __init__(self, fail_on=None):
        self.events = []
        self.unregistered = []
        self.fail_on = fail_on

    def notify(self, event):
        if self.fail_on is not None and isinstance(event, self.fail_on):
            raise OSError("emitter down")
        self.events.append(event)

    def unregister_observer(self, observer, event_types=None):
        self.events.append(UNREGISTERED)
        self.unregistered.append(observer)


class NetworkEnvironmentStub(INetworkEnvironment):
    """A network environment whose initialize() records the call or raises.

    INetworkEnvironment.__init__ needs a plugin directory and a full
    environment config; the test case's setup reads only these methods.
    """

    def __init__(self, record, initialize_error=None):
        self.name = "docker_compose_stub"
        self.record = record
        self.initialize_error = initialize_error

    def initialize(self, test_config, output_dir, event_manager, global_config):
        self.record.append(INITIALIZE)
        if self.initialize_error:
            raise self.initialize_error

    def setup_environment(self, *args, **kwargs):
        pass

    def generate_environment_services(self, paths, timestamp):
        pass

    def prepare_environment(self):
        pass

    def launch_environment_services(self):
        pass

    def run(self):
        pass

    def deploy_services(self):
        pass

    def teardown_environment(self):
        pass

    def handle_event(self, event):
        pass

    def _do_deploy_services(self):
        pass

    def _do_teardown_environment(self):
        pass


class PluginManagerStub:
    """Hands back the network environment, or raises before it exists."""

    def __init__(self, plugin, create_error=None):
        self.plugin = plugin
        self.create_error = create_error

    def create_environment_manager(self, **kwargs):
        if self.create_error:
            raise self.create_error
        return self.plugin


class CaseHost(EnvironmentManagementMixin):
    """The real environment mixin, with the attributes its setup reads."""

    def __init__(self, event_manager, plugin_manager):
        self.logger = logging.getLogger("environment-initialization-test")
        self.test_name = "init_case"
        self.test_config = SimpleNamespace(
            name="init_case",
            network_environment=SimpleNamespace(type="docker_compose"),
            execution_environment=[],
        )
        self.test_experiment_dir = "/nonexistent/init_case"
        self.global_config = None
        self.event_manager = event_manager
        self.emitter_registry = EmitterRegistry(event_manager)
        self.plugin_manager = plugin_manager
        self.service_managers = []
        self.environment_plugin_manager = []
        self.execution_environment_plugins = []


def build(initialize_error=None, create_error=None):
    events = RecordingEventManager()
    plugin = NetworkEnvironmentStub(events.events, initialize_error)
    host = CaseHost(events, PluginManagerStub(plugin, create_error))
    return host, events


def kinds(events):
    return [e if isinstance(e, str) else type(e) for e in events.events]


def test_initialization_is_reported_started_just_before_initialize():
    host, events = build()

    host.setup_environment()

    order = kinds(events)
    started_at = order.index(EnvironmentInitializationStartedEvent)
    assert order.index(EnvironmentSetupStartedEvent) < started_at
    assert order[started_at + 1] == INITIALIZE
    assert order.index(EnvironmentSetupCompletedEvent) > started_at + 1
    assert order.count(EnvironmentInitializationStartedEvent) == 1
    assert EnvironmentInitializationFailedEvent not in order

    started = events.events[started_at]
    assert started.get_type() == "environment.initialization_started"
    assert started.entity_id == "docker_compose_init_case"
    assert started.environment_name == "init_case"
    assert started.environment_type == "docker_compose"
    assert started.data["initialization_type"] == "network"


def test_an_initialize_that_raises_is_reported_failed_and_raised_again():
    host, events = build(initialize_error=RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        host.setup_environment()

    order = kinds(events)
    assert order.index(EnvironmentInitializationStartedEvent) < order.index(INITIALIZE)
    failed_at = order.index(EnvironmentInitializationFailedEvent)
    assert order[failed_at - 1] == INITIALIZE
    assert order.index(EnvironmentSetupFailedEvent) > failed_at
    assert EnvironmentSetupCompletedEvent not in order

    failed = events.events[failed_at]
    assert failed.get_type() == "environment.initialization_failed"
    assert failed.entity_id == "docker_compose_init_case"
    assert failed.error_message == "boom"
    assert failed.error_details == {"error_type": "RuntimeError"}


def test_a_failure_before_initialize_reports_no_initialization():
    host, events = build(create_error=ValueError("no docker_compose plugin"))

    with pytest.raises(ValueError, match="no docker_compose plugin"):
        host.setup_environment()

    order = kinds(events)
    assert EnvironmentInitializationStartedEvent not in order
    assert EnvironmentInitializationFailedEvent not in order
    assert INITIALIZE not in order
    assert EnvironmentSetupFailedEvent in order


def test_the_completed_emitter_carries_its_duration_and_details():
    events = RecordingEventManager()
    emitter = EnvironmentEventEmitter(events)

    emitter.emit_environment_initialization_completed(
        environment_id="network_docker_compose_env",
        environment_name="env",
        environment_type="network_docker_compose",
        duration_seconds=1.5,
        initialization_details={"k": "v"},
    )
    emitter.emit_environment_initialization_completed(
        environment_id="network_docker_compose_env",
        environment_name="env",
        environment_type="network_docker_compose",
    )

    first, second = events.events
    assert type(first) is EnvironmentInitializationCompletedEvent
    assert first.get_type() == "environment.initialization_completed"
    assert first.duration == 1.5
    assert first.data["duration"] == 1.5
    assert first.initialization_details == {"k": "v"}
    assert second.duration == 0.0
    assert second.initialization_details == {}


class DeliveredEvents:
    """An observer that keeps every event the EventManager delivers to it."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


def test_the_initialization_events_reach_an_observer_of_a_real_event_manager():
    # The package's autouse fixture resets the singleton again after the test.
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    observer = DeliveredEvents()
    event_manager.register_observer(observer)
    record = []
    host = CaseHost(
        event_manager,
        PluginManagerStub(NetworkEnvironmentStub(record, RuntimeError("boom"))),
    )

    with pytest.raises(RuntimeError, match="boom"):
        host.setup_environment()

    delivered = [
        type(e)
        for e in observer.events
        if isinstance(
            e,
            (
                EnvironmentInitializationStartedEvent,
                EnvironmentInitializationFailedEvent,
            ),
        )
    ]
    assert delivered == [
        EnvironmentInitializationStartedEvent,
        EnvironmentInitializationFailedEvent,
    ]
    assert record == [INITIALIZE]


DEPLOYMENT_COMPLETED = "environment.deployment_completed"
SUBSCRIBED_EVENT_TYPES = [DEPLOYMENT_COMPLETED, "experiment.completed"]


class ListeningNetworkEnvironment(NetworkEnvironmentStub):
    """A network environment that keeps every event delivered to it."""

    def __init__(self, record, initialize_error=None):
        super().__init__(record, initialize_error)
        self.heard = []

    def on_event(self, event):
        self.heard.append(event)


class SubscribingPluginManager:
    """Builds the environment subscribed to the event manager it is handed.

    A Docker Compose environment registers itself this way when it is built,
    before the test case calls its initialize().
    """

    def __init__(self, plugin):
        self.plugin = plugin

    def create_environment_manager(self, **kwargs):
        kwargs["event_manager"].register_observer(
            self.plugin, event_types=SUBSCRIBED_EVENT_TYPES
        )
        return self.plugin


def subscriptions_of(event_manager, plugin):
    """Return the event types the plugin is registered for, ``"*"`` for all."""
    types = [
        event_type
        for event_type, entries in event_manager.observers.items()
        if any(observer is plugin for _, observer in entries)
    ]
    if any(observer is plugin for _, observer in event_manager.global_observers):
        types.append("*")
    return types


def build_subscribed(initialize_error=None):
    # The package's autouse fixture resets the singleton again after the test.
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    plugin = ListeningNetworkEnvironment([], initialize_error)
    host = CaseHost(event_manager, SubscribingPluginManager(plugin))
    return host, event_manager, plugin


def deploy_elsewhere(event_manager):
    EnvironmentEventEmitter(event_manager).emit_environment_deployment_completed(
        environment_id="docker_compose_later_case",
        environment_name="later_case",
        environment_type="DockerComposeEnvironment",
        success=True,
        deployed_services={"server": "deployed"},
        duration=0.1,
    )


def test_an_environment_whose_initialize_raised_hears_no_later_event():
    host, event_manager, plugin = build_subscribed(RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        host.setup_environment()

    assert plugin not in host.environment_plugin_manager
    assert subscriptions_of(event_manager, plugin) == []
    deploy_elsewhere(event_manager)
    assert plugin.heard == []


def test_an_environment_whose_initialize_returned_stays_subscribed():
    host, event_manager, plugin = build_subscribed()

    host.setup_environment()

    assert host.environment_plugin_manager == [plugin]
    assert sorted(subscriptions_of(event_manager, plugin)) == sorted(
        SUBSCRIBED_EVENT_TYPES
    )
    deploy_elsewhere(event_manager)
    assert [event.get_type() for event in plugin.heard] == [DEPLOYMENT_COMPLETED]


def test_an_initialize_that_raises_unregisters_the_environment_once():
    host, events = build(initialize_error=RuntimeError("boom"))
    plugin = host.plugin_manager.plugin

    with pytest.raises(RuntimeError, match="boom"):
        host.setup_environment()

    assert events.unregistered == [plugin]
    # It still hears its own failure, and is gone when the set-up's is told
    order = kinds(events)
    failed_at = order.index(EnvironmentInitializationFailedEvent)
    assert order[failed_at:] == [
        EnvironmentInitializationFailedEvent,
        UNREGISTERED,
        EnvironmentSetupFailedEvent,
    ]


def test_a_failed_event_that_cannot_be_sent_still_unregisters_the_environment():
    """The error of the send is the one that goes on."""
    events = RecordingEventManager(fail_on=EnvironmentInitializationFailedEvent)
    plugin = NetworkEnvironmentStub(events.events, RuntimeError("boom"))
    host = CaseHost(events, PluginManagerStub(plugin))

    with pytest.raises(OSError, match="emitter down") as raised:
        host.setup_environment()

    assert str(raised.value.__context__) == "boom"
    assert events.unregistered == [plugin]


def test_an_unregister_that_fails_is_logged_and_hides_no_error(caplog, monkeypatch):
    """The error of initialize() goes on; the other one is a WARNING."""
    host, events = build(initialize_error=RuntimeError("boom"))
    # PANTHER's logger factory may turn the logger's propagation off
    monkeypatch.setattr(host.logger, "propagate", True)

    with patch.object(
        events, "unregister_observer", side_effect=ValueError("unregister failed")
    ):
        with pytest.raises(RuntimeError, match="boom"):
            host.setup_environment()

    [warning] = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "'NetworkEnvironmentStub'" in warning
    assert "ValueError: unregister failed" in warning


def test_without_an_event_manager_there_is_nothing_to_unsubscribe_from(
    caplog, monkeypatch
):
    """The error of initialize() goes on, and no WARNING speaks of another."""
    plugin = NetworkEnvironmentStub([], RuntimeError("boom"))
    host = CaseHost(None, PluginManagerStub(plugin))
    host.emitter_registry = None
    monkeypatch.setattr(host.logger, "propagate", True)

    with pytest.raises(RuntimeError, match="boom"):
        host.setup_environment()

    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []
    assert [r for r in caplog.records if r.levelno == logging.ERROR] != []


class RefusingNetworkEnvironment(ListeningNetworkEnvironment):
    """A network environment that takes no configuration."""

    @property
    def config(self):
        return None

    @config.setter
    def config(self, value):
        raise RuntimeError("boom")


def fail_configuration(host, plugin):
    """Make the plugin refuse the test's configuration."""
    plugin.__class__ = RefusingNetworkEnvironment


def fail_started_event(host, plugin):
    """Make the initialization started event impossible to send."""
    emitter = host.emitter_registry.environment_emitter
    emitter.emit_environment_initialization_started = boom


def fail_completed_event(host, plugin):
    """Make the plugin's initialization completed event impossible to send."""
    plugin.notify_environment_initialized = boom


def interrupt_initialize(host, plugin):
    """Press Ctrl-C while the plugin initializes."""
    plugin.initialize_error = KeyboardInterrupt("boom")


def boom(**kwargs):
    """Stand in for a step of the set-up that raises."""
    raise RuntimeError("boom")


@pytest.mark.parametrize(
    "fail",
    [
        fail_configuration,
        fail_started_event,
        fail_completed_event,
        interrupt_initialize,
    ],
)
def test_an_environment_whose_set_up_ended_early_hears_no_later_event(fail):
    """The teardown does not reach it, so it is unsubscribed here, once."""
    host, event_manager, plugin = build_subscribed()
    fail(host, plugin)

    with patch.object(
        event_manager, "unregister_observer", wraps=event_manager.unregister_observer
    ) as unregister:
        with pytest.raises((RuntimeError, KeyboardInterrupt), match="boom"):
            host.setup_environment()

    assert [call.args for call in unregister.call_args_list] == [(plugin,)]
    assert host.environment_plugin_manager == []
    assert subscriptions_of(event_manager, plugin) == []


def test_a_set_up_that_built_no_environment_unregisters_nothing():
    host, events = build(create_error=ValueError("no docker_compose plugin"))

    with pytest.raises(ValueError, match="no docker_compose plugin"):
        host.setup_environment()

    assert events.unregistered == []

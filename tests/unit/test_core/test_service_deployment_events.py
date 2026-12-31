"""Deploying a test's services reports each service's deployment to the observers.

The host is the two real test-case mixins. Its environment is set up through
the real setup_environment, with a network environment and an execution
environment, then deployed and torn down. Each service manager is built on the
real event mixin and emitter, and the events go through a real EventManager to
an observer, so the EventManager's duplicate check applies.
"""

import logging
from types import SimpleNamespace

import pytest

from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.events.environment.events import (
    EnvironmentDeploymentCompletedEvent,
    EnvironmentDeploymentFailedEvent,
    EnvironmentDestroyedEvent,
    EnvironmentReadyEvent,
    EnvironmentTeardownCompletedEvent,
)
from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import (
    ServiceDeploymentCompletedEvent,
    ServiceDeploymentFailedEvent,
    ServiceDeploymentStartedEvent,
)
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.environments.execution_environment.execution_environment_interface import (  # noqa: E501
    IExecutionEnvironment,
)
from panther.plugins.environments.network_environment.network_environment_interface import (  # noqa: E501
    INetworkEnvironment,
)
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.services.service_event_mixin import ServiceManagerEventMixin
from panther.plugins.services.services_interface import IServiceManager

TEST_NAME = "deployment_case"
DEPLOYMENT_EVENTS = (
    ServiceDeploymentStartedEvent,
    ServiceDeploymentCompletedEvent,
    ServiceDeploymentFailedEvent,
)


class StandInManager(ServiceManagerEventMixin, IServiceManager):
    """A service manager with the real event mixin and emitter, and no templates.

    IServiceManager.__init__ needs a plugin directory and a full service
    config; the deployment's events read only what IPlugin.__init__ and this
    constructor set. Both managers share one class, as two picoquic services do.
    """

    def __init__(self, event_manager, service_name, ports):
        IPlugin.__init__(self)
        self.service_name = service_name
        self.implementation_name = "picoquic"
        self.service_type = "iut"
        self.ports = ports
        self.service_config_to_test = SimpleNamespace(
            protocol=SimpleNamespace(name="quic")
        )
        self.event_emitter = ServiceEventEmitter(event_manager)


class NetworkEnvironmentStub(INetworkEnvironment):
    """A network environment whose run() is counted and may raise.

    INetworkEnvironment.__init__ needs a plugin directory and a full
    environment config; the test case's setup, deployment and teardown read
    only these members.
    """

    def __init__(self, run_error=None):
        self.name = "docker_compose_stub"
        self.run_error = run_error
        self.runs = 0
        self.teardown_complete = False

    def run(self):
        self.runs += 1
        if self.run_error:
            raise self.run_error

    def initialize(self, test_config, output_dir, event_manager, global_config):
        pass

    def setup_environment(self, *args, **kwargs):
        pass

    def generate_environment_services(self, paths, timestamp):
        pass

    def prepare_environment(self):
        pass

    def launch_environment_services(self):
        pass

    def deploy_services(self):
        pass

    def teardown_environment(self):
        self.teardown_complete = True

    def handle_event(self, event):
        pass

    def _do_deploy_services(self):
        pass

    def _do_teardown_environment(self):
        pass


class ExecutionEnvironmentStub(IExecutionEnvironment):
    """An execution environment the test case's setup and teardown can hold."""

    def __init__(self):
        self.teardown_complete = False

    def initialize(self, *args, **kwargs):
        pass

    def setup_environment(self, *args, **kwargs):
        pass

    def update_environment(self, *args, **kwargs):
        pass

    def teardown_environment(self):
        self.teardown_complete = True

    def handle_event(self, event):
        pass

    def _do_deploy_services(self):
        pass

    def _do_teardown_environment(self):
        pass


class PluginManagerStub:
    """Hands back the environment the test configuration names."""

    def __init__(self, environments):
        self.environments = environments

    def create_environment_manager(self, environment, **kwargs):
        return self.environments[environment]


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes their steps read."""

    def __init__(self, event_manager, network, execution, service_managers):
        self.logger = logging.getLogger("service-deployment-test")
        self.test_name = TEST_NAME
        self.test_config = SimpleNamespace(
            name=TEST_NAME,
            network_environment=SimpleNamespace(type="docker_compose"),
            execution_environment=[SimpleNamespace(type="strace")],
        )
        self.test_experiment_dir = "/nonexistent/deployment_case"
        self.global_config = None
        self.event_manager = event_manager
        self.emitter_registry = EmitterRegistry(event_manager)
        self.plugin_manager = PluginManagerStub(
            {"docker_compose": network, "strace": execution}
        )
        self.service_managers = service_managers
        self.environment_plugin_manager = []
        self.execution_environment_plugins = []


class DeliveredEvents:
    """An observer that keeps every event the EventManager delivers to it."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


def build(run_error=None):
    """Set up a host with a server and a client of one class; return its parts."""
    # The package's autouse fixture resets the singleton again after the test.
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    observer = DeliveredEvents()
    event_manager.register_observer(observer)
    network = NetworkEnvironmentStub(run_error)
    execution = ExecutionEnvironmentStub()
    managers = [
        StandInManager(event_manager, "server", ["4443:4443"]),
        StandInManager(event_manager, "client", []),
    ]
    host = CaseHost(event_manager, network, execution, managers)
    host.setup_environment()
    return host, network, execution, observer


def deployment_events(observer):
    return [
        (type(e).__name__, e.data["service_name"])
        for e in observer.events
        if isinstance(e, DEPLOYMENT_EVENTS)
    ]


def test_each_service_reports_its_deployment_started_then_completed():
    host, network, _, observer = build()

    host.deploy_services()

    assert deployment_events(observer) == [
        ("ServiceDeploymentStartedEvent", "server"),
        ("ServiceDeploymentStartedEvent", "client"),
        ("ServiceDeploymentCompletedEvent", "server"),
        ("ServiceDeploymentCompletedEvent", "client"),
    ]
    started = [e for e in observer.events if type(e) is ServiceDeploymentStartedEvent]
    completed = [
        e for e in observer.events if type(e) is ServiceDeploymentCompletedEvent
    ]
    assert [e.entity_id for e in started] == [
        "iut_picoquic_server",
        "iut_picoquic_client",
    ]
    assert [e.entity_id for e in completed] == [e.entity_id for e in started]
    for event in started:
        assert event.data["environment"] == "NetworkEnvironmentStub"
        assert event.data["deployment_config"] == {"test_case": TEST_NAME}
    server, client = completed
    assert server.data["ports"] == ["4443:4443"]
    assert client.data["ports"] == []
    for event in completed:
        assert event.data["environment"] == "NetworkEnvironmentStub"
        duration = event.data["deployment_details"]["duration_seconds"]
        assert isinstance(duration, float) and duration >= 0
    assert network.runs == 1


def error_lines(caplog):
    """Return the ERROR lines of the test case's log."""
    records = [r for r in caplog.records if r.name == "service-deployment-test"]
    return [r.getMessage() for r in records if r.levelno == logging.ERROR]


def test_a_failed_run_reports_each_service_failed_and_raises(caplog, monkeypatch):
    host, network, _, observer = build(run_error=RuntimeError("compose up failed"))
    # PANTHER's logger factory may turn the logger's propagation off
    monkeypatch.setattr(host.logger, "propagate", True)

    with pytest.raises(RuntimeError, match="compose up failed"):
        host.deploy_services()

    assert deployment_events(observer) == [
        ("ServiceDeploymentStartedEvent", "server"),
        ("ServiceDeploymentStartedEvent", "client"),
        ("ServiceDeploymentFailedEvent", "server"),
        ("ServiceDeploymentFailedEvent", "client"),
    ]
    failed = [e for e in observer.events if type(e) is ServiceDeploymentFailedEvent]
    assert [e.entity_id for e in failed] == [
        "iut_picoquic_server",
        "iut_picoquic_client",
    ]
    for event in failed:
        assert event.data["environment"] == "NetworkEnvironmentStub"
        assert event.data["error_message"] == "compose up failed"
        assert event.data["error_type"] == "RuntimeError"
    assert error_lines(caplog) == [
        "Failed to deploy services: compose up failed",
        "Service deployment failed: compose up failed",
    ]
    assert network.runs == 1


@pytest.mark.parametrize(
    ("error", "environment_failures"),
    [(RuntimeError("not sent"), 1), (KeyboardInterrupt("not sent"), 0)],
    ids=["error", "ctrl-c"],
)
def test_an_environments_event_that_cannot_be_sent_fails_no_service(
    caplog, monkeypatch, error, environment_failures
):
    """The services started; only the environment's completed event is missing.

    The error still goes on, and the environment reports its deployment failed:
    it lasts until its completed event has been sent. The one error line names
    the environment, and the failed event still lists every service.
    """
    host, network, _, observer = build()
    monkeypatch.setattr(host.logger, "propagate", True)
    notify = host.event_manager.notify

    def send(event):
        if isinstance(event, EnvironmentDeploymentCompletedEvent):
            raise error
        return notify(event)

    monkeypatch.setattr(host.event_manager, "notify", send)

    with pytest.raises(type(error), match="not sent"):
        host.deploy_services()

    assert deployment_events(observer) == [
        ("ServiceDeploymentStartedEvent", "server"),
        ("ServiceDeploymentStartedEvent", "client"),
        ("ServiceDeploymentCompletedEvent", "server"),
        ("ServiceDeploymentCompletedEvent", "client"),
    ]
    failed = [
        e for e in observer.events if isinstance(e, EnvironmentDeploymentFailedEvent)
    ]
    assert [e.entity_id for e in failed] == [network.name] * environment_failures
    assert [e.data["error_message"] for e in failed] == [
        "not sent"
    ] * environment_failures
    assert [e.data["failed_services"] for e in failed] == [
        ["server", "client"]
    ] * environment_failures
    assert (
        error_lines(caplog)
        == ["Environment deployment failed: not sent"] * environment_failures
    )
    assert not [e for e in observer.events if isinstance(e, EnvironmentReadyEvent)]
    assert network.runs == 1


def test_a_ready_event_that_cannot_be_sent_is_no_environments_failure(
    caplog, monkeypatch
):
    """Every environment has deployed by then, so the line names none of them."""
    host, _, _, observer = build()
    monkeypatch.setattr(host.logger, "propagate", True)
    notify = host.event_manager.notify

    def send(event):
        if isinstance(event, EnvironmentReadyEvent):
            raise RuntimeError("not sent")
        return notify(event)

    monkeypatch.setattr(host.event_manager, "notify", send)

    with pytest.raises(RuntimeError, match="not sent"):
        host.deploy_services()

    assert error_lines(caplog) == ["Service deployment failed: not sent"]
    assert not [
        e for e in observer.events if isinstance(e, EnvironmentDeploymentFailedEvent)
    ]


def test_a_second_environments_failed_run_is_told_as_the_services(caplog, monkeypatch):
    """The first environment's deployed services do not count for the second.

    A test case sets up one network environment; the second one is put into the
    host's list here, since deploy_services goes through every one it finds.
    """
    host, first, _, observer = build()
    monkeypatch.setattr(host.logger, "propagate", True)
    second = NetworkEnvironmentStub(RuntimeError("compose up failed"))
    second.name = "second_stub"
    host.environment_plugin_manager.append(second)

    with pytest.raises(RuntimeError, match="compose up failed"):
        host.deploy_services()

    assert (first.runs, second.runs) == (1, 1)
    assert error_lines(caplog) == [
        "Failed to deploy services: compose up failed",
        "Service deployment failed: compose up failed",
    ]
    failed = [
        e for e in observer.events if isinstance(e, EnvironmentDeploymentFailedEvent)
    ]
    assert [e.entity_id for e in failed] == ["second_stub"]


def test_the_network_environment_is_held_once_and_runs_once():
    host, network, execution, _ = build()

    assert host.environment_plugin_manager == [network, execution]

    host.deploy_services()

    assert network.runs == 1


def test_teardown_names_the_network_environment():
    host, _, _, observer = build()
    host.deploy_services()

    host.teardown_environment()

    torn_down = [
        e
        for e in observer.events
        if isinstance(e, (EnvironmentTeardownCompletedEvent, EnvironmentDestroyedEvent))
    ]
    assert [type(e) for e in torn_down] == [
        EnvironmentTeardownCompletedEvent,
        EnvironmentDestroyedEvent,
    ]
    for event in torn_down:
        assert event.entity_id == f"NetworkEnvironmentStub_{TEST_NAME}"
        assert event.environment_type == "NetworkEnvironmentStub"

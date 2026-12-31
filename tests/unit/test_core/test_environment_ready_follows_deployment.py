"""A test case reports its environment ready once every network environment deployed."""

import logging
from types import SimpleNamespace

import pytest

from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.events.environment.events import (
    EnvironmentDeploymentCompletedEvent,
    EnvironmentDeploymentFailedEvent,
    EnvironmentDeploymentStartedEvent,
    EnvironmentReadyEvent,
)
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.plugins.environments.execution_environment.execution_environment_interface import (  # noqa: E501
    IExecutionEnvironment,
)
from panther.plugins.environments.network_environment.network_environment_interface import (  # noqa: E501
    INetworkEnvironment,
)


class RecordingEventManager:
    """Keeps every event the emitters send, in order.

    With ``fail_on``, an event of that class is recorded and then raises,
    standing in for an event manager check or an emitter that raises. A real
    event manager whose check raised would neither record nor deliver it.
    """

    def __init__(self, fail_on=None):
        self.events = []
        self.fail_on = fail_on

    def notify(self, event):
        self.events.append(event)
        if self.fail_on is not None and isinstance(event, self.fail_on):
            raise RuntimeError(f"{type(event).__name__} emit failed")


class ComposeStub(INetworkEnvironment):
    """A network environment whose run() passes or raises.

    INetworkEnvironment.__init__ needs a plugin directory and a full
    environment config; deploy_services reads only these members.
    """

    def __init__(self, run_error=None):
        self.name = "docker_compose_stub"
        self.run_error = run_error

    def run(self):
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
        pass

    def handle_event(self, event):
        pass

    def _do_deploy_services(self):
        pass

    def _do_teardown_environment(self):
        pass


class ExecutionStub(IExecutionEnvironment):
    """An execution environment listed after the network environment."""

    def __init__(self):
        self.name = "strace_stub"

    def initialize(self, *args, **kwargs):
        pass

    def setup_environment(self, *args, **kwargs):
        pass

    def update_environment(self, *args, **kwargs):
        pass

    def teardown_environment(self):
        pass

    def handle_event(self, event):
        pass

    def _do_deploy_services(self):
        pass

    def _do_teardown_environment(self):
        pass


def service(name):
    """A service manager with the members get_service_names_and_metadata reads."""
    return SimpleNamespace(
        service_name=name,
        get_service_type=lambda: "iut",
        get_implementation_name=lambda: "picoquic",
        get_supported_features=lambda: {},
        service_config_to_test=SimpleNamespace(protocol=SimpleNamespace(name="quic")),
    )


class CaseHost(EnvironmentManagementMixin):
    """The real environment mixin, with the attributes deploy_services reads."""

    def __init__(self, event_manager, environment_plugins):
        self.logger = logging.getLogger("environment-ready-test")
        self.test_name = "ready_case"
        self.test_config = SimpleNamespace(
            name="ready_case",
            network_environment=SimpleNamespace(type="docker_compose"),
        )
        self.emitter_registry = EmitterRegistry(event_manager)
        self.service_managers = [service("server"), service("client")]
        self.environment_plugin_manager = environment_plugins


def ready_events(events):
    return [e for e in events if isinstance(e, EnvironmentReadyEvent)]


def failed_events(events):
    return [e for e in events if isinstance(e, EnvironmentDeploymentFailedEvent)]


def test_one_ready_event_follows_the_deployment_and_names_each_environment_once():
    events = RecordingEventManager()
    plugin = ComposeStub()
    # A network environment listed twice is still named once; the setup itself
    # lists it only once.
    host = CaseHost(events, [plugin, plugin])

    host.deploy_services()

    ready = ready_events(events.events)
    assert len(ready) == 1
    assert events.events[-1] is ready[0]
    completed = [
        i
        for i, e in enumerate(events.events)
        if isinstance(e, EnvironmentDeploymentCompletedEvent)
    ]
    assert completed and completed[-1] < len(events.events) - 1

    event = ready[0]
    assert event.get_type() == "environment.ready"
    assert event.entity_id == "docker_compose_ready_case"
    assert event.environment_name == "ready_case"
    assert event.environment_type == "docker_compose"
    assert event.readiness_checks == {
        "deployed_services": ["server", "client"],
        "environments": ["ComposeStub"],
    }


def test_no_ready_event_when_run_raises():
    events = RecordingEventManager()
    host = CaseHost(events, [ComposeStub(run_error=RuntimeError("compose up failed"))])

    with pytest.raises(RuntimeError, match="compose up failed"):
        host.deploy_services()

    assert ready_events(events.events) == []
    # The one failed event names the network environment whose run() raised.
    [failed] = failed_events(events.events)
    assert failed.entity_id == "docker_compose_stub"
    assert failed.environment_type == "ComposeStub"
    assert failed.error_message == "compose up failed"
    assert failed.error_type == "RuntimeError"
    assert failed.error_details == {}


def test_a_failure_after_every_environment_deployed_sends_no_environment_failed_event():
    events = RecordingEventManager(fail_on=EnvironmentReadyEvent)
    host = CaseHost(events, [ComposeStub(), ExecutionStub()])

    with pytest.raises(RuntimeError, match="EnvironmentReadyEvent emit failed"):
        host.deploy_services()

    # The network environment deployed, then the ready event failed to send.
    completed = [
        e for e in events.events if isinstance(e, EnvironmentDeploymentCompletedEvent)
    ]
    assert [e.entity_id for e in completed] == ["docker_compose_stub"]
    # The stub records the ready event before raising.
    assert len(ready_events(events.events)) == 1
    assert failed_events(events.events) == []


def test_a_failure_while_the_started_event_is_sent_names_that_environment():
    events = RecordingEventManager(fail_on=EnvironmentDeploymentStartedEvent)
    host = CaseHost(events, [ComposeStub(), ExecutionStub()])

    with pytest.raises(
        RuntimeError, match="EnvironmentDeploymentStartedEvent emit failed"
    ):
        host.deploy_services()

    [failed] = failed_events(events.events)
    assert failed.entity_id == "docker_compose_stub"
    assert failed.environment_type == "ComposeStub"


class ClassifiedExecutionStub(ExecutionStub):
    """An execution environment that counts the times it is classified."""

    def __init__(self):
        super().__init__()
        self.classified = 0

    def is_network_environment(self):
        self.classified += 1
        return False


@pytest.fixture
def host_log(caplog, monkeypatch):
    """Capture the test case logger's records once each.

    PANTHER's logger factory may turn the logger's propagation off, so
    caplog's handler is attached to the logger itself, and propagation is
    turned off for the test so that the root logger's copy of that handler
    does not capture each record a second time.
    """
    logger = logging.getLogger("environment-ready-test")
    monkeypatch.setattr(logger, "propagate", False)
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


#: How each of the four per-plugin debug lines of deploy_services starts.
PLUGIN_DEBUG_LINE_STARTS = (
    "Processing environment plugin",
    "Plugin MRO",
    "is_network_environment()",
    "isinstance(env_plugin, INetworkEnvironment)",
)


def plugin_debug_lines(log, plugin_class):
    """Return the four debug lines deploy_services logs for one plugin class."""
    messages = [
        r.getMessage()
        for r in log.records
        if r.name == "environment-ready-test" and r.levelno == logging.DEBUG
    ]
    name = plugin_class.__name__
    start = messages.index(f"Processing environment plugin: {plugin_class} - {name}")
    return messages[start : start + 4]


@pytest.mark.parametrize(
    ("level", "classified"),
    [(logging.INFO, 0), (logging.DEBUG, 1)],
    ids=["info", "debug"],
)
def test_a_plugin_is_classified_for_the_debug_lines_only_at_debug_level(
    host_log, level, classified
):
    host_log.set_level(level, logger="environment-ready-test")
    plugin = ClassifiedExecutionStub()
    host = CaseHost(RecordingEventManager(), [ComposeStub(), plugin])

    host.deploy_services()

    assert plugin.classified == classified
    if level == logging.DEBUG:
        mro = [cls.__name__ for cls in ClassifiedExecutionStub.__mro__]
        assert plugin_debug_lines(host_log, ClassifiedExecutionStub) == [
            f"Processing environment plugin: {ClassifiedExecutionStub} - "
            "ClassifiedExecutionStub",
            f"Plugin MRO: {mro}",
            "is_network_environment(): False",
            "isinstance(env_plugin, INetworkEnvironment): False",
        ]
    else:
        assert not [
            r
            for r in host_log.records
            if r.getMessage().startswith(PLUGIN_DEBUG_LINE_STARTS)
        ]


class LevelLoweringComposeStub(ComposeStub):
    """A network environment whose run() lowers the test case's logger to DEBUG."""

    def run(self):
        logging.getLogger("environment-ready-test").setLevel(logging.DEBUG)


def test_a_level_lowered_during_the_deployment_reaches_the_next_plugin(caplog):
    caplog.set_level(logging.INFO, logger="environment-ready-test")
    plugin = ClassifiedExecutionStub()
    host = CaseHost(RecordingEventManager(), [LevelLoweringComposeStub(), plugin])

    host.deploy_services()

    assert plugin.classified == 1


class RaisingClassificationStub(ExecutionStub):
    """An execution environment whose classification raises."""

    def is_network_environment(self):
        raise RuntimeError("classification failed")


class RaisingNetworkStub(ComposeStub):
    """A network environment whose classification raises."""

    def is_network_environment(self):
        raise RuntimeError("network classification failed")


def test_a_classification_that_raises_at_debug_level_does_not_end_the_deployment(
    host_log,
):
    """A raising classification is logged, and the deployment goes on past it.

    A raising execution environment comes first and a raising network
    environment after it: the network environment must still deploy, and
    each plugin keeps all four of its debug lines.
    """
    host_log.set_level(logging.DEBUG, logger="environment-ready-test")
    events = RecordingEventManager()
    host = CaseHost(events, [RaisingClassificationStub(), RaisingNetworkStub()])

    host.deploy_services()

    completed = [
        e for e in events.events if isinstance(e, EnvironmentDeploymentCompletedEvent)
    ]
    assert [e.entity_id for e in completed] == ["docker_compose_stub"]
    assert len(ready_events(events.events)) == 1
    for plugin_class, message, is_network in (
        (RaisingClassificationStub, "classification failed", False),
        (RaisingNetworkStub, "network classification failed", True),
    ):
        mro = [cls.__name__ for cls in plugin_class.__mro__]
        assert plugin_debug_lines(host_log, plugin_class) == [
            f"Processing environment plugin: {plugin_class} - "
            f"{plugin_class.__name__}",
            f"Plugin MRO: {mro}",
            f"is_network_environment() raised: RuntimeError('{message}')",
            f"isinstance(env_plugin, INetworkEnvironment): {is_network}",
        ]


class Unprintable:
    """A classification result whose text cannot be made."""

    def __format__(self, spec):
        """Raise, as formatting such a result does."""
        raise ValueError("cannot format")


class UnprintableClassificationStub(ExecutionStub):
    """An execution environment whose classification result cannot be printed."""

    def is_network_environment(self):
        return Unprintable()


def test_a_classification_that_cannot_be_printed_does_not_end_the_deployment(
    host_log,
):
    host_log.set_level(logging.DEBUG, logger="environment-ready-test")
    events = RecordingEventManager()
    host = CaseHost(events, [UnprintableClassificationStub(), ComposeStub()])

    host.deploy_services()

    assert len(ready_events(events.events)) == 1
    assert plugin_debug_lines(host_log, UnprintableClassificationStub)[2] == (
        "is_network_environment() raised: ValueError('cannot format')"
    )


def test_a_service_manager_without_a_service_config_reports_an_unknown_protocol():
    host = CaseHost(RecordingEventManager(), [])
    host.service_managers = [
        SimpleNamespace(
            service_name="bare",
            get_service_type=lambda: "iut",
            get_implementation_name=lambda: "picoquic",
            get_supported_features=lambda: {},
        )
    ]

    metadata = host.get_service_names_and_metadata()

    assert metadata["bare"]["config"]["protocol"] == "unknown"


def test_no_ready_event_without_a_network_environment():
    events = RecordingEventManager()
    host = CaseHost(events, [])

    host.deploy_services()

    assert ready_events(events.events) == []


class DeliveredEvents:
    """An observer that keeps every event the EventManager delivers to it."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


def test_the_ready_event_reaches_an_observer_of_a_real_event_manager():
    # The package's autouse fixture resets the singleton again after the test.
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    observer = DeliveredEvents()
    event_manager.register_observer(observer)
    plugin = ComposeStub()
    host = CaseHost(event_manager, [plugin, plugin])

    host.deploy_services()

    ready = ready_events(observer.events)
    assert len(ready) == 1
    assert ready[0].readiness_checks["environments"] == ["ComposeStub"]

"""An Ivy tester's compile-started event names its service, test and protocol.

The managers are built as an experiment builds them: the minimal example is
loaded with load_full_config, and the real test-case mixins' setup_services
creates them through a real PluginManager. Each test points DOCKER_HOST at a
dead socket and HOME at a temporary folder, restores the variables a
DockerBuilder's first initialization writes, and resets the PluginManager,
DockerBuilder and EventManager singletons before and after it.

The event a tester sends when its compile commands are generated must carry
the service's own id and name, so that it joins the service's other lifecycle
events, and the test it compiles and the protocol it compiles for.
"""

import logging
from pathlib import Path

import pytest

from panther.config import ConfigurationManager
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.events.service.events import TesterAnalysisStartedEvent
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.plugin_manager import PluginManager

pytest.importorskip(
    "panther.plugins.services.testers.panther_ivy.panther_ivy",
    reason="panther_ivy submodule not available",
)

REPO_ROOT = Path(__file__).resolve().parents[6]
MINIMAL_EXAMPLE = (
    REPO_ROOT / "experiment-config" / "base" / "experiment_config_example_minimal.yaml"
)

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"

# The variables a DockerBuilder's first initialization writes into os.environ
# when it is built with no config and a non-empty DOCKER_HOST.
DOCKER_BUILDER_ENVIRONMENT = [
    ("DOCKER_BUILDKIT", "1"),
    ("COMPOSE_DOCKER_CLI_BUILD", "1"),
    ("DOCKER_PY_VERBOSE", "1"),
]

# The minimal example's Ivy testers: the test's index, the service's name and
# the Ivy test it compiles.
IVY_TESTERS = [
    (0, "ivy_server", "quic_client_test_max"),
    (1, "ivy_client", "quic_server_test_stream"),
]


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


def reset_singletons():
    """Reset the PluginManager, DockerBuilder and EventManager singletons."""
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()
    EventManager.reset_instance()


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    """Point HOME at a temporary folder and DOCKER_HOST at a dead socket."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
    for name, value in DOCKER_BUILDER_ENVIRONMENT:
        monkeypatch.setenv(name, value)


@pytest.fixture(autouse=True)
def fresh_singletons():
    """Reset the singletons before and after each test."""
    reset_singletons()
    yield
    reset_singletons()


def build_managers(tmp_path, index):
    """Return the managers of the minimal example's test ``index``, by name.

    Args:
        tmp_path: The folder the test case writes its experiment output under.
        index: The index of the test in the minimal example.

    Returns:
        A dict mapping each service's name to its manager.
    """
    global_config, experiment = ConfigurationManager().load_full_config(
        str(MINIMAL_EXAMPLE)
    )
    test = experiment.tests[index]
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("ivy-compile-started-event-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = event_manager
    host.emitter_registry = EmitterRegistry(event_manager)
    host.plugin_manager = PluginManager(
        plugin_directories=None,
        event_manager=event_manager,
        global_config=global_config,
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    return {manager.service_name: manager for manager in host.service_managers}


def compile_started_events(manager, monkeypatch):
    """Generate the manager's compile commands; return its compile-started events.

    Args:
        manager: An Ivy tester's service manager.
        monkeypatch: The ``pytest.MonkeyPatch`` that records the events.

    Returns:
        The TesterAnalysisStartedEvent objects the manager sent.
    """
    event_manager = manager.event_emitter.event_manager
    sent = []
    notify = event_manager.notify

    def record(event, *args, **kwargs):
        sent.append(event)
        return notify(event, *args, **kwargs)

    monkeypatch.setattr(event_manager, "notify", record)
    manager.generate_compile_commands()
    return [event for event in sent if isinstance(event, TesterAnalysisStartedEvent)]


@pytest.mark.parametrize(("index", "service", "ivy_test"), IVY_TESTERS)
def test_the_compile_started_event_names_its_service_test_and_protocol(
    tmp_path, monkeypatch, index, service, ivy_test
):
    manager = build_managers(tmp_path, index)[service]

    events = compile_started_events(manager, monkeypatch)

    assert len(events) == 1
    event = events[0]
    assert event.entity_id == f"testers_panther_ivy_{service}"
    assert event.data["tester_name"] == service
    assert event.data["inputs"]["test_name"] == f"compilation_{ivy_test}"
    assert "'protocol': 'quic'" in event.data["inputs"]["tester_config"]

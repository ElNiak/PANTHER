"""A test's services are set up in its execution order: each client after its target.

The host is the real service-management mixin, given a real TestConfig. Only
the plugin manager is stood in: by default it finds every implementation in its
catalog and hands back a service manager that records the order it was created
in. A service whose manager cannot be created is refused with a named error, so
the test fails at setup, before any image is built.
"""

import logging
from types import SimpleNamespace

import pytest

from panther.config.core.models.environment import NetworkEnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.service import (
    ImplementationConfig,
    ProtocolConfig,
    ServiceConfig,
)
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.exceptions.experiment_exceptions import PluginValidationError
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin


class RecordingEventManager:
    """Keeps every event the emitters send, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)


class PluginManagerStub:
    """Finds the plugins it is given and creates a manager per service, in call order.

    Every plugin id is found unless it is in ``missing``, or, when ``present`` is
    given, unless it is not in ``present``; one in ``no_directory`` is found with
    no implementation directory. The catalog lists the ids in ``present`` and no
    other. With ``no_manager`` set, manager creation hands back nothing.
    """

    def __init__(
        self,
        create_error=None,
        missing=(),
        no_directory=(),
        no_manager=False,
        present=None,
    ):
        self.created = []
        self.create_error = create_error
        self.missing = missing
        self.present = present
        self.no_directory = no_directory
        self.no_manager = no_manager
        self.plugin_catalog = SimpleNamespace(catalog=self)

    def __iter__(self):
        """Yield the catalog ids this stub holds: those in ``present``, or none."""
        return iter(self.present or ())

    def get(self, plugin_id):
        if plugin_id in self.missing:
            return None
        if self.present is not None and plugin_id not in self.present:
            return None
        if plugin_id in self.no_directory:
            return SimpleNamespace(file_path=None)
        return SimpleNamespace(file_path=f"/plugins/{plugin_id}")

    def create_service_manager(self, service_config_to_test, **kwargs):
        if self.create_error:
            raise self.create_error
        if self.no_manager:
            return None
        manager = SimpleNamespace(config=service_config_to_test)
        self.created.append(manager)
        return manager


class RecordingHandler(logging.Handler):
    """Keeps every message logged to it."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class CaseHost(ServiceManagementMixin):
    """The real service-management mixin, with the attributes its setup reads."""

    def __init__(self, test_config, plugin_manager):
        self.logger = logging.getLogger("service-setup-order-test")
        self.test_name = test_config.name
        self.test_config = test_config
        self.services = test_config.services
        self.emitter_registry = EmitterRegistry(RecordingEventManager())
        self.plugin_manager = plugin_manager
        self.event_manager = None
        self.global_config = None
        self.service_managers = []


def service(implementation, kind, role, target=None):
    return ServiceConfig(
        implementation=ImplementationConfig(name=implementation, type=kind),
        protocol=ProtocolConfig(name="quic", role=role, target=target),
    )


def build_test_config(services):
    return TestConfig(
        name="setup_order",
        network_environment=NetworkEnvironmentConfig(type="docker_compose"),
        services=services,
    )


@pytest.fixture
def log():
    handler = RecordingHandler()
    logger = logging.getLogger("service-setup-order-test")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler
    logger.removeHandler(handler)


def set_up(services, plugin_manager=None):
    plugin_manager = plugin_manager or PluginManagerStub()
    host = CaseHost(build_test_config(services), plugin_manager)
    host.setup_services()
    return host


def test_a_tester_client_is_set_up_after_the_iut_server_it_targets(log):
    host = set_up(
        {
            "tester": service("panther_ivy", "testers", "client", target="server"),
            "server": service("picoquic", "iut", "server"),
        }
    )

    assert [m.service_name for m in host.service_managers] == ["server", "tester"]
    assert [m.service_name for m in host.plugin_manager.created] == [
        "server",
        "tester",
    ]
    assert log.messages.index("Setting up implementation: server") < (
        log.messages.index("Setting up tester: tester")
    )
    assert any(
        m.startswith("Implementation server set up successfully (")
        for m in log.messages
    )
    assert any(
        m.startswith("Tester tester set up successfully (") for m in log.messages
    )


def test_a_server_tester_comes_before_the_iut_client_that_targets_it():
    host = set_up(
        {
            "client": service("picoquic", "iut", "client", target="tester"),
            "tester": service("panther_ivy", "testers", "server", target="client"),
        }
    )

    assert [m.service_name for m in host.service_managers] == ["tester", "client"]


def test_services_with_no_dependency_keep_their_configured_order():
    host = set_up(
        {
            "server": service("picoquic", "iut", "server"),
            "tester": service("panther_ivy", "testers", "server"),
        }
    )

    assert [m.service_name for m in host.service_managers] == ["server", "tester"]


def test_each_manager_carries_its_service_configuration():
    services = {
        "client": service("picoquic", "iut", "client", target="server"),
        "server": service("picoquic", "iut", "server"),
    }

    host = set_up(services)

    by_name = {m.service_name: m for m in host.service_managers}
    assert by_name["server"].protocol_role == "server"
    assert by_name["client"].protocol_target == "server"
    assert by_name["client"].config is host.services["client"]


def test_a_failing_manager_creation_is_logged_and_raised(log):
    plugin_manager = PluginManagerStub(create_error=RuntimeError("no plugin dir"))

    with pytest.raises(RuntimeError, match="no plugin dir"):
        set_up({"server": service("picoquic", "iut", "server")}, plugin_manager)

    assert "Failed to setup implementation server: no plugin dir" in log.messages


def client_and_quiche_server():
    """Return a picoquic client listed before the quiche server it targets."""
    return {
        "client": service("picoquic", "iut", "client", target="server"),
        "server": service("quiche", "iut", "server"),
    }


def test_a_service_whose_plugin_is_not_in_the_catalog_is_refused_at_setup(log):
    plugin_manager = PluginManagerStub(missing=("iut:quiche",))

    with pytest.raises(PluginValidationError) as refusal:
        set_up(client_and_quiche_server(), plugin_manager)

    assert str(refusal.value) == (
        "Service 'server' cannot be set up: no plugin iut:quiche is in the "
        "plugin catalog"
    )
    assert refusal.value.context == {"plugin_name": "quiche", "plugin_type": "iut"}
    assert plugin_manager.created == []
    assert f"Failed to setup implementation server: {refusal.value}" in log.messages


def test_a_tester_named_by_an_iut_plugin_is_refused_at_setup():
    plugin_manager = PluginManagerStub(present=("iut:picoquic",))
    assert plugin_manager.plugin_catalog.catalog.get("iut:picoquic") is not None
    assert plugin_manager.plugin_catalog.catalog.get("tester:picoquic") is None

    with pytest.raises(PluginValidationError) as refusal:
        set_up(
            {"ivy": service("picoquic", "testers", "server")},
            plugin_manager,
        )

    assert str(refusal.value) == (
        "Service 'ivy' cannot be set up: no plugin tester:picoquic is in the "
        "plugin catalog; it names 'picoquic' as a tester (implementation.type "
        "'testers'), but 'picoquic' is an IUT plugin: set implementation.type to "
        "'iut'"
    )
    assert plugin_manager.created == []


def test_a_service_naming_a_plugin_no_service_can_use_is_refused_at_setup():
    plugin_manager = PluginManagerStub(present=("service:legacy",))

    with pytest.raises(PluginValidationError) as refusal:
        set_up({"server": service("legacy", "iut", "server")}, plugin_manager)

    assert str(refusal.value) == (
        "Service 'server' cannot be set up: no plugin iut:legacy is in the plugin "
        "catalog; it names 'legacy' as an IUT (implementation.type 'iut'), but "
        "'legacy' is not an IUT or tester plugin (it is registered as a legacy "
        "service plugin): name an IUT or tester plugin in implementation.name"
    )
    assert plugin_manager.created == []


def test_a_service_whose_plugin_has_no_implementation_directory_is_refused():
    plugin_manager = PluginManagerStub(no_directory=("iut:quiche",))

    with pytest.raises(PluginValidationError) as refusal:
        set_up(client_and_quiche_server(), plugin_manager)

    assert str(refusal.value) == (
        "Service 'server' cannot be set up: plugin 'iut:quiche' has no "
        "implementation directory"
    )
    assert plugin_manager.created == []


def test_a_service_the_plugin_manager_makes_no_manager_for_is_refused():
    plugin_manager = PluginManagerStub(no_manager=True)
    host = CaseHost(build_test_config(client_and_quiche_server()), plugin_manager)

    with pytest.raises(PluginValidationError) as refusal:
        host.setup_services()

    assert str(refusal.value) == (
        "Service 'server' cannot be set up: the plugin manager returned no "
        "manager for plugin 'iut:quiche'"
    )
    assert host.service_managers == []

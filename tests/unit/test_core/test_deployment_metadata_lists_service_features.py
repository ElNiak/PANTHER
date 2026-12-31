"""The deployment metadata and the deploy log name each service's feature flags."""

import logging
from types import SimpleNamespace

from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.services.base.quic_service_base import BaseQUICServiceManager
from panther.plugins.services.services_interface import IServiceManager

QUIC_FLAGS = {
    "client": True,
    "server": True,
    "0rtt": True,
    "migration": True,
    "multipath": False,
    "qlog": True,
}


def configure(manager, service_name, implementation_name):
    """Set what the metadata reads, without IServiceManager.__init__'s templates."""
    IPlugin.__init__(manager)
    manager.service_name = service_name
    manager.implementation_name = implementation_name
    manager.service_config_to_test = SimpleNamespace(
        implementation=SimpleNamespace(type="iut", name=implementation_name),
        protocol=SimpleNamespace(name="quic"),
    )


class PlainManager(IServiceManager):
    """A service manager that declares no feature flags."""

    def __init__(self, service_name):
        configure(self, service_name, "plain")

    def handle_event(self, event):
        pass


class QuicManager(BaseQUICServiceManager):
    """A QUIC service manager with the QUIC base's real feature flags."""

    def __init__(self, service_name):
        configure(self, service_name, "picoquic")

    def handle_event(self, event):
        pass

    def _get_binary_name(self):
        return "picoquicdemo"

    def _get_implementation_name(self):
        return "picoquic"

    def _get_client_specific_args(self, **kwargs):
        return []

    def _get_server_specific_args(self, **kwargs):
        return []


class CaseHost(EnvironmentManagementMixin):
    """The real environment mixin, with the attributes its deploy reads."""

    def __init__(self, service_managers):
        self.logger = logging.getLogger("deployment-features-test")
        self.test_name = "features_case"
        self.emitter_registry = None
        self.service_managers = service_managers
        self.environment_plugin_manager = []


def test_a_manager_without_flags_declares_none():
    assert PlainManager("tester").get_supported_features() == {}


def test_the_metadata_carries_each_service_s_flags():
    host = CaseHost([QuicManager("server"), PlainManager("tester")])

    metadata = host.get_service_names_and_metadata()

    assert metadata["server"]["features"] == QUIC_FLAGS
    assert metadata["tester"]["features"] == {}


def test_deploying_logs_one_line_per_service_naming_its_flags(caplog, monkeypatch):
    host = CaseHost([QuicManager("server"), PlainManager("tester")])
    # PANTHER's logging setup turns propagation off on new loggers, so caplog's
    # root handler would see nothing; the level is set too, or an absent line
    # could not be told from a filtered one.
    monkeypatch.setattr(host.logger, "propagate", True)

    with caplog.at_level(logging.DEBUG, logger=host.logger.name):
        host.deploy_services()

    messages = [r.getMessage() for r in caplog.records if r.name == host.logger.name]
    # Nothing is emitted before the feature lines, so no line says so.
    assert "Emitted service_setup_started event" not in messages
    feature_lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == host.logger.name
        and r.levelno == logging.INFO
        and "features:" in r.getMessage()
    ]
    assert feature_lines == [
        "Service 'server' (picoquic) features: client=True, server=True, "
        "0rtt=True, migration=True, multipath=False, qlog=True",
        "Service 'tester' (plain) features: none declared",
    ]

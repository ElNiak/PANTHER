"""The service builder logs a config class or a version file it could not load.

When the plugin config resolver fails for an implementation, the service is
built with the plain ServiceConfig, its plugin fields unchecked; when the
version its protocol names cannot be loaded, the config class's own default
version is used. The service builder's warnings are not kept past the service,
so each is also logged at WARNING on the service builder's logger.
"""

import copy
import logging

import pytest

import panther.plugins.core.plugin_config_resolver as plugin_config_resolver
from panther.config import ConfigurationManager
from panther.config.core.components.builders import ExperimentBuilder, ServiceBuilder
from panther.config.core.models.service import ServiceConfig

SERVER = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "role": "server", "version": "rfc9000"},
}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


class Recorder(logging.Handler):
    """Keep the message of every record at WARNING or above."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture
def warnings_logged():
    logger = ServiceBuilder().logger
    recorder = Recorder()
    logger.addHandler(recorder)
    yield recorder.messages
    logger.removeHandler(recorder)


def _experiment():
    return {
        "tests": [
            {
                "name": "t",
                "network_environment": {"type": "docker_compose"},
                "services": {"srv": copy.deepcopy(SERVER)},
            }
        ]
    }


class FailingResolver:
    def resolve_service_config_class(self, *args):
        raise RuntimeError("the resolver failed")


def test_a_config_class_the_resolver_could_not_give_is_logged(
    monkeypatch, warnings_logged
):
    ConfigurationManager()
    monkeypatch.setattr(
        plugin_config_resolver,
        "get_plugin_config_resolver",
        lambda: FailingResolver(),
    )

    experiment = ExperimentBuilder().build(_experiment())

    assert type(experiment.tests[0].services["srv"]) is ServiceConfig
    assert warnings_logged == [
        "Could not resolve config class for picoquic: the resolver failed"
    ]


def test_a_version_the_config_class_could_not_load_is_logged(
    monkeypatch, warnings_logged
):
    ConfigurationManager()
    load_version = ServiceConfig.load_version.__func__

    def failing_for_a_named_version(cls, *args, **kwargs):
        if kwargs.get("protocol_version_override") is not None:
            raise RuntimeError("no such version file")
        return load_version(cls, *args, **kwargs)

    monkeypatch.setattr(
        ServiceConfig, "load_version", classmethod(failing_for_a_named_version)
    )

    ExperimentBuilder().build(_experiment())

    assert warnings_logged == [
        "Could not load version for picoquic: no such version file"
    ]

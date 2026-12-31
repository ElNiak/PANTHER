"""A service manager's initialization logs its name and a redacted config summary.

``ServiceManagerMixin.standardized_initialization``, which a service manager runs
while it is built when it calls ``standard_iut_initialization`` or
``standard_tester_initialization`` (picoquic, ping_pong, frr_bgp and the Ivy
tester do), logs at DEBUG one line naming the manager class,
the implementation and the service type, then a summary of the service config.
The summary masks the values of sensitive keys, such as a secret in the
service's environment, which the raw config repr it replaced printed in clear.
"""

import logging
from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.services.iut.quic.picoquic.picoquic import PicoquicServiceManager

MANAGER_LOGGER = f"{PicoquicServiceManager.__module__}.PicoquicServiceManager"
MINIMAL_CONFIG = (
    Path(__file__).resolve().parents[4]
    / "experiment-config"
    / "base"
    / "experiment_config_example_minimal.yaml"
)
SECRET_VALUE = "s3cr3t-value"
TOKEN_VALUE = "tok-value"


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def manager_lines():
    """Return the list of the lines the picoquic manager's logger emits.

    The factory configures the manager's logger first, since its first
    configuration clears the handlers a test attached before it.
    """
    logger = LoggerFactory.get_logger(MANAGER_LOGGER)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _LineCollector()
    logger.addHandler(collector)
    yield collector.lines
    logger.removeHandler(collector)
    logger.setLevel(level)


@pytest.fixture
def service_config(tmp_path):
    """Load the minimal config's picoquic client with secrets in its environment."""
    data = yaml.safe_load(MINIMAL_CONFIG.read_text())
    service = data["tests"][0]["services"]["picoquic_client"]
    service["environment"] = {
        "SECRET_KEY": SECRET_VALUE,
        "TOKEN": TOKEN_VALUE,
        "MODE": "plain",
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(data))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    return experiment.tests[0].services["picoquic_client"]


def _build_manager(service):
    """Build the manager with the arguments the plugin factory passes."""
    return PicoquicServiceManager(
        service_config_to_test=service,
        service_type=service.implementation.type,
        protocol=service.protocol,
        implementation_name=service.implementation.name,
        event_manager=None,
        emitter_registry=None,
        global_config=None,
        test_case=None,
    )


def test_initialization_names_the_manager_and_the_service_type(
    manager_lines, service_config
):
    """The first line names the class, the implementation and the service type."""
    _build_manager(service_config)

    initializing = [line for line in manager_lines if line.startswith("Initializing")]
    assert initializing == ["Initializing PicoquicServiceManager for 'picoquic' - iut"]


def test_initialization_logs_a_redacted_config_summary(manager_lines, service_config):
    """The config line is a summary whose sensitive values are masked."""
    _build_manager(service_config)

    loaded = [line for line in manager_lines if line.startswith("Loaded ")]
    assert len(loaded) == 1
    assert loaded[0].startswith(
        "Loaded PicoquicServiceManager configuration for 'picoquic': Config: "
    )
    assert "environment(MODE=plain, SECRET_KEY=<SECRET>, TOKEN=<TOKEN>)" in loaded[0]
    assert not [
        line for line in manager_lines if SECRET_VALUE in line or TOKEN_VALUE in line
    ]

"""The Ivy tester's environment lines mask a secret from its service config.

While the Ivy tester's service manager is built it adds its environment
variables, the service's YAML ``environment`` among them, and logs one DEBUG
line per variable, "Added Ivy environment variable NAME=value". A sensitive
name's value is masked on that line; any other value is shown. The manager's
environment keeps every value.
"""

import logging
from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.services.testers.panther_ivy.panther_ivy import (
    PantherIvyServiceManager,
)

MANAGER_LOGGER = f"{PantherIvyServiceManager.__module__}.PantherIvyServiceManager"
MINIMAL_CONFIG = (
    Path(__file__).resolve().parents[6]
    / "experiment-config"
    / "base"
    / "experiment_config_example_minimal.yaml"
)
PASSWORD_VALUE = "pa55-hidden"
TOKEN_VALUE = "t0k3n-hidden"
READABLE_VALUE = "rlog-visible"


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def service_config(tmp_path):
    """Load the minimal config's Ivy tester; add secrets to its environment."""
    data = yaml.safe_load(MINIMAL_CONFIG.read_text())
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(data))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    service = experiment.tests[0].services["ivy_server"]
    service.environment = {
        "DB_PASSWORD": PASSWORD_VALUE,
        "GITHUB_TOKEN": TOKEN_VALUE,
        "RUST_LOG": READABLE_VALUE,
    }
    return service


@pytest.fixture
def manager_lines(service_config):
    """Return the list of the lines the Ivy manager's logger emits.

    It runs after the config is loaded, and the factory configures the
    manager's logger first, since its first configuration clears the handlers
    a test attached before it.
    """
    logger = LoggerFactory.get_logger(MANAGER_LOGGER)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _LineCollector()
    logger.addHandler(collector)
    yield collector.lines
    logger.removeHandler(collector)
    logger.setLevel(level)


def _build_manager(service):
    """Build the manager with the arguments the plugin factory passes."""
    return PantherIvyServiceManager(
        service_config_to_test=service,
        service_type=service.implementation.type,
        protocol=service.protocol,
        implementation_name=service.implementation.name,
        event_manager=None,
        emitter_registry=None,
        global_config=None,
        test_case=None,
    )


def _added_lines(lines, name):
    prefix = f"Added Ivy environment variable {name}="
    return [line for line in lines if line.startswith(prefix)]


@pytest.mark.parametrize("name", ["DB_PASSWORD", "GITHUB_TOKEN"])
def test_a_sensitive_variables_line_masks_its_value(
    manager_lines, service_config, name
):
    """The variable's line is logged, with its value masked."""
    _build_manager(service_config)

    assert _added_lines(manager_lines, name) == [
        f"Added Ivy environment variable {name}=<masked>"
    ]


def test_no_line_holds_a_secret_value(manager_lines, service_config):
    """No line the manager logs while it is built holds a secret value."""
    _build_manager(service_config)

    assert manager_lines
    assert not [
        line for line in manager_lines if PASSWORD_VALUE in line or TOKEN_VALUE in line
    ]


def test_a_readable_variables_line_shows_its_value(manager_lines, service_config):
    """A variable whose name is not sensitive is shown with its value."""
    _build_manager(service_config)

    assert _added_lines(manager_lines, "RUST_LOG") == [
        f"Added Ivy environment variable RUST_LOG={READABLE_VALUE}"
    ]


def test_the_environment_keeps_every_value(service_config):
    """The manager's environment holds the values its lines mask."""
    manager = _build_manager(service_config)

    assert manager.environments["DB_PASSWORD"] == PASSWORD_VALUE
    assert manager.environments["GITHUB_TOKEN"] == TOKEN_VALUE
    assert manager.environments["RUST_LOG"] == READABLE_VALUE

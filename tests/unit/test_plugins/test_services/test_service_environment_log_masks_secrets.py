"""A service manager's environment lines mask a secret from its version file.

While a service manager is built it loads the ``env`` section of its version
config into its environment and logs one DEBUG line per variable, "Set
environment variable NAME=value". A sensitive name's value is masked on that
line, and so are the value of a variable that takes in such a one and the user
part of an address; any other value is shown. The manager's environment keeps
every value.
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
    """Load the minimal config's picoquic client; add secrets to its version env."""
    data = yaml.safe_load(MINIMAL_CONFIG.read_text())
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(data))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    service = experiment.tests[0].services["picoquic_client"]
    version_config = dict(service.implementation.version_config or {})
    version_config["env"] = {
        **(version_config.get("env") or {}),
        "DB_PASSWORD": PASSWORD_VALUE,
        "API_TOKEN": 4242,
        "GITHUB_TOKEN": TOKEN_VALUE,
        "RUST_LOG": READABLE_VALUE,
    }
    service.implementation.version_config = version_config
    return service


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


def _set_lines(lines, name):
    prefix = f"Set environment variable {name}="
    return [line for line in lines if line.startswith(prefix)]


@pytest.mark.parametrize("name", ["DB_PASSWORD", "API_TOKEN", "GITHUB_TOKEN"])
def test_a_sensitive_variables_line_masks_its_value(
    manager_lines, service_config, name
):
    """The variable's line is logged, with its value masked."""
    _build_manager(service_config)

    lines = _set_lines(manager_lines, name)

    assert len(lines) == 1
    assert lines[0] == (
        f"Set environment variable {name}=<masked> for service picoquic_client"
    )


def test_no_line_holds_a_secret_value(manager_lines, service_config):
    """No line the manager logs while it is built holds a secret value."""
    _build_manager(service_config)

    assert manager_lines
    assert not [
        line
        for line in manager_lines
        if PASSWORD_VALUE in line or TOKEN_VALUE in line or "=4242 " in line
    ]


def test_a_readable_variables_line_shows_its_value(manager_lines, service_config):
    """A variable whose name is not sensitive is shown with its value."""
    _build_manager(service_config)

    expected = f"Set environment variable RUST_LOG={READABLE_VALUE}"
    assert _set_lines(manager_lines, "RUST_LOG") == [
        f"{expected} for service picoquic_client"
    ]


@pytest.mark.parametrize(
    "value, shown",
    [
        pytest.param("--key $API_TOKEN", "<masked>", id="takes-in-a-secret"),
        pytest.param("again $FIRST", "<masked>", id="through-another"),
        pytest.param("on $RUST_LOG", "on $RUST_LOG", id="takes-in-no-secret"),
        pytest.param("pg://me:canary@host/db", "pg://<REDACTED>@host/db", id="address"),
        pytest.param(
            ["pg://me:canary@host/db"], "['pg://<REDACTED>@host/db']", id="a-list"
        ),
        pytest.param(["$API_TOKEN"], "<masked>", id="a-list-takes-in-a-secret"),
    ],
)
def test_a_line_hides_a_secret_inside_another_variable_or_an_address(
    manager_lines, service_config, value, shown
):
    """The line hides it; the manager's environment keeps the value as written."""
    env = service_config.implementation.version_config["env"]
    env |= {"FIRST": "$DB_PASSWORD", "OTHER": value}

    manager = _build_manager(service_config)

    assert _set_lines(manager_lines, "OTHER") == [
        f"Set environment variable OTHER={shown} for service picoquic_client"
    ]
    assert manager.environments["OTHER"] == str(value)


def test_the_environment_keeps_every_value(service_config):
    """The manager's environment holds the values its lines mask."""
    manager = _build_manager(service_config)

    assert manager.environments["DB_PASSWORD"] == PASSWORD_VALUE
    assert manager.environments["API_TOKEN"] == "4242"
    assert manager.environments["GITHUB_TOKEN"] == TOKEN_VALUE

"""The shipped configs' logging sections load, at the levels their runs need.

The logging examples that set TRACE load as validate and run load them, and the
minimal examples keep the Ivy tester's and the port manager's DEBUG lines.
``panther config validate`` loads a config with
``load_and_validate_experiment_config`` and then ``load_global_config``;
``panther run`` loads it with ``load_full_config``. They need no Docker daemon:
ConfigurationManager still opens a Docker client, and a missing daemon is only
logged.
"""

import importlib.util
import logging
from pathlib import Path

import pytest

from panther.config import ConfigurationManager
from panther.config.core.models.global_config import LoggingLevel

REPOSITORY = Path(__file__).resolve().parents[3]

LOGGING_EXAMPLES = (
    REPOSITORY / "experiment-config" / "examples" / "debugging" / "logging"
)

# The base configs that run the panther_ivy tester in Docker Compose, with
# service_managers and docker_compose at DEBUG
MINIMAL_EXAMPLES = [
    "experiment_config_example_minimal.yaml",
    "experiment_config_example_minimal_docker.yaml",
    "experiment_config_example_minimal_docker_no_buildx.yaml",
]

# The panther_ivy tester is an optional submodule; validate's plugin check
# needs its plugin module in the panther being tested. find_spec imports the
# parent package first, and raises when the submodule's folder does not exist
# at all; a module missing anywhere else still raises
IVY_TESTER_PACKAGE = "panther.plugins.services.testers.panther_ivy"
try:
    IVY_TESTER_MISSING = (
        importlib.util.find_spec(f"{IVY_TESTER_PACKAGE}.panther_ivy") is None
    )
except ModuleNotFoundError as error:
    if error.name != IVY_TESTER_PACKAGE:
        raise
    IVY_TESTER_MISSING = True

# Each example that sets TRACE, on a feature level or on an observer
TRACE_EXAMPLES = [
    "test_logging_docker_focus.yaml",
    "test_logging_event_focus.yaml",
    "test_logging_full_debug.yaml",
    "test_logging_network_focus.yaml",
    "test_logging_service_focus.yaml",
]

# Validate's plugin check needs every tester an example names to be present,
# and service_focus names the panther_ivy tester
VALIDATE_EXAMPLES = [
    (
        pytest.param(
            example,
            marks=pytest.mark.skipif(
                IVY_TESTER_MISSING,
                reason="names the panther_ivy tester, whose submodule is not "
                "checked out",
            ),
        )
        if example == "test_logging_service_focus.yaml"
        else example
    )
    for example in TRACE_EXAMPLES
]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


class _Warnings(logging.Handler):
    """Keep the text of each WARNING-or-higher record."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.mark.parametrize("example", VALIDATE_EXAMPLES)
def test_validate_loads_the_example(example):
    """Validate loads each example that sets TRACE.

    The docker_focus and network_focus cases pin earlier behaviour: their TRACE
    keys were not declared feature levels before the keys became the registry's
    features, so they loaded before the config accepted TRACE. All five
    examples now set TRACE on declared levels.
    """
    path = str(LOGGING_EXAMPLES / example)
    manager = ConfigurationManager(experiment_file=path)

    experiment_config = manager.load_and_validate_experiment_config()
    manager.load_global_config(path)

    assert experiment_config.tests


@pytest.mark.parametrize("example", TRACE_EXAMPLES)
def test_run_loads_the_example(example, monkeypatch):
    """Run loads each example that sets TRACE.

    The docker_focus and network_focus cases pin earlier behaviour: their TRACE
    keys were not declared feature levels before the keys became the registry's
    features, so they loaded before the config accepted TRACE. All five
    examples now set TRACE on declared levels, so the load logs no warning
    about a feature_levels key.
    """
    test_logger = logging.getLogger("test_logging_example_configs_load.run")
    test_logger.setLevel(logging.WARNING)
    warnings = _Warnings()
    test_logger.addHandler(warnings)
    # The manager's logger is shared; the load logs to the test's own instead
    monkeypatch.setattr(
        ConfigurationManager, "logger", property(lambda self: test_logger)
    )
    try:
        _, experiment_config = ConfigurationManager().load_full_config(
            str(LOGGING_EXAMPLES / example)
        )
    finally:
        test_logger.removeHandler(warnings)

    assert experiment_config.tests
    assert [m for m in warnings.messages if "logging.feature_levels." in m] == []


def test_a_declared_feature_keeps_its_trace_level():
    global_config, _ = ConfigurationManager().load_full_config(
        str(LOGGING_EXAMPLES / "test_logging_service_focus.yaml")
    )

    assert global_config.logging.feature_levels.service_managers == LoggingLevel.TRACE


@pytest.mark.parametrize("example", MINIMAL_EXAMPLES)
def test_a_minimal_example_shows_the_ivy_and_port_managers_debug_lines(example):
    """The Ivy tester and the port manager log at DEBUG, like their neighbours.

    Each has a feature of its own, so service_managers and docker_compose at
    DEBUG do not show their lines.
    """
    global_config, _ = ConfigurationManager().load_full_config(
        str(REPOSITORY / "experiment-config" / "base" / example)
    )
    levels = global_config.logging.feature_levels

    assert levels.ivy_operations == LoggingLevel.DEBUG
    assert levels.port_management == LoggingLevel.DEBUG

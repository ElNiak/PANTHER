"""Shipped configs load with no 'Unknown field' warning for an environment entry.

The experiment builder checks each network- and execution-environment entry
against the config class its plugin registered, and the 'panther.config' logger
warns ``Unknown field(s) in ...`` for each entry that sets a key the class does
not declare. The minimal example, which ``panther run`` is documented with, and
the Shadow output-collection config must load without such a line. Each config
is loaded through ``load_full_config``, as ``panther run`` loads it.

The Shadow config's services still set two implementation keys no service
schema declares, so its check reads only the environment lines. The minimal
example's services name the panther_ivy tester, whose fields are declared by
that plugin's schema: without the submodule they warn too, so the check of
every line needs it.
"""

import importlib.util
import logging
from pathlib import Path

import pytest

from panther.config import ConfigurationManager
from panther.core.utils.logger_factory import LoggerFactory

REPOSITORY = Path(__file__).resolve().parents[3]
MINIMAL_EXAMPLE = (
    REPOSITORY / "experiment-config" / "base" / "experiment_config_example_minimal.yaml"
)
SHADOW_MINIMAL = (
    REPOSITORY
    / "tests"
    / "integration"
    / "output_collection"
    / "test_configs"
    / "shadow_ns_minimal.yaml"
)
CONFIG_LOGGER = "panther.config"
ENVIRONMENT_LABELS = ("in network environment", "in execution environment")

# The panther_ivy tester is an optional submodule, and its schema declares the
# fields the minimal example's Ivy services set. find_spec imports the parent
# package first, and raises when the submodule's folder does not exist at all;
# a module missing anywhere else still raises
IVY_TESTER_PACKAGE = "panther.plugins.services.testers.panther_ivy"
try:
    IVY_TESTER_MISSING = (
        importlib.util.find_spec(f"{IVY_TESTER_PACKAGE}.panther_ivy") is None
    )
except ModuleNotFoundError as error:
    if error.name != IVY_TESTER_PACKAGE:
        raise
    IVY_TESTER_MISSING = True


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """Load with a fresh HOME and a DOCKER_HOST nothing listens on.

    Loading then reads no user file and reaches no Docker daemon.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def config_lines():
    """Return the list of the lines the 'panther.config' logger emits.

    The factory configures the logger first, since its first configuration
    clears the handlers a test attached before it.
    """
    logger = LoggerFactory.get_logger(CONFIG_LOGGER)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _LineCollector()
    logger.addHandler(collector)
    yield collector.lines
    logger.removeHandler(collector)
    logger.setLevel(level)


def _load(path):
    _, experiment = ConfigurationManager().load_full_config(str(path))
    return experiment


def _unknown_lines(lines):
    return [line for line in lines if line.startswith("Unknown field")]


def _environment_lines(lines):
    return [
        line
        for line in _unknown_lines(lines)
        if any(label in line for label in ENVIRONMENT_LABELS)
    ]


def _copy_with(tmp_path, source, anchor, inserted):
    """Write a copy of ``source`` with ``inserted`` placed after ``anchor``."""
    text = source.read_text()
    assert text.count(anchor) == 1
    path = tmp_path / source.name
    path.write_text(text.replace(anchor, anchor + inserted))
    return path


def test_the_minimal_example_logs_no_unknown_environment_field(config_lines):
    """No environment entry of the minimal example sets an undeclared key."""
    assert _load(MINIMAL_EXAMPLE).tests

    assert _environment_lines(config_lines) == []


@pytest.mark.skipif(
    IVY_TESTER_MISSING,
    reason="names the panther_ivy tester, whose submodule is not checked out",
)
def test_the_minimal_example_logs_no_unknown_field(config_lines):
    """No part of the minimal example sets an undeclared key."""
    assert _load(MINIMAL_EXAMPLE).tests

    assert _unknown_lines(config_lines) == []


def test_an_undeclared_execution_environment_key_in_the_minimal_example_is_warned(
    config_lines, tmp_path
):
    """The check above reads the line memcheck's schema logs for a stray key."""
    copy = _copy_with(
        tmp_path,
        MINIMAL_EXAMPLE,
        '      - type: "memcheck"\n',
        "        trace_all_syscalls: True\n",
    )

    _load(copy)

    lines = _environment_lines(config_lines)
    assert len(lines) == 1
    assert lines[0].startswith(
        "Unknown field(s) in execution environment 'memcheck': ['trace_all_syscalls']"
    )


def test_the_shadow_config_logs_no_unknown_environment_field(config_lines):
    """The Shadow config's network environment sets only declared keys."""
    assert _load(SHADOW_MINIMAL).tests

    assert _environment_lines(config_lines) == []


def test_the_shadow_config_stops_after_fifteen_simulated_seconds():
    """The Shadow config sets its simulation length through general.stop_time."""
    (test,) = _load(SHADOW_MINIMAL).tests

    assert test.network_environment.type == "shadow_ns"
    assert test.network_environment.general["stop_time"] == "15s"


def test_an_undeclared_network_environment_key_in_the_shadow_config_is_warned(
    config_lines, tmp_path
):
    """The check above reads the line the Shadow schema logs for a stray key.

    Were the Shadow schema not found, the builder would fall back to the base
    class and log no 'Unknown field' line at all.
    """
    copy = _copy_with(
        tmp_path,
        SHADOW_MINIMAL,
        "      type: shadow_ns\n",
        '      shadow:\n        duration: "15s"\n',
    )

    _load(copy)

    lines = _environment_lines(config_lines)
    assert len(lines) == 1
    assert lines[0].startswith(
        "Unknown field(s) in network environment 'shadow_ns': ['shadow']"
    )

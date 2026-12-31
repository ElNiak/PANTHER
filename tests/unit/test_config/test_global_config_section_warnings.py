"""Undeclared keys inside the global configuration's sections are warned at load.

``GlobalConfigBuilder`` checks the top-level global keys and then walks every
section whose type is a config model (logging, paths, docker and its
user_mapping, progress, fast_fail, metrics and each observer), at any depth.
Each undeclared key adds one 'Unknown field' warning to the build context, the
'panther.config' logger logs one ``Unknown field(s) in global config section``
line per section, and the load goes on. ``logging.feature_levels`` is not
walked: its keys are checked against the feature registry elsewhere.
"""

import logging
from pathlib import Path

import pytest

from panther.config import ConfigurationManager
from panther.config.core.components.builders import GlobalConfigBuilder
from panther.core.utils.logger_factory import LoggerFactory

REPOSITORY = Path(__file__).resolve().parents[3]
ERROR_CATEGORIES_EXAMPLE = (
    REPOSITORY
    / "experiment-config"
    / "examples"
    / "failure"
    / "fast_fail"
    / "test_fast_fail_error_categories.yaml"
)
CONFIG_LOGGER = "panther.config"
SECTION_LABEL = "in global config section"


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


def _section_warnings(config_dict):
    """Build the global config and return its section warnings."""
    builder = GlobalConfigBuilder()
    builder.build(config_dict, resolve_env=False)
    return [
        warning
        for warning in builder.context.warnings
        if "in global configuration section" in warning
    ]


def test_an_undeclared_fast_fail_key_is_warned():
    """A key FastFailConfig does not declare is named with its section."""
    warnings = _section_warnings({"fast_fail": {"no_such_key": True}})

    assert warnings == [
        "Unknown field 'no_such_key' in global configuration section 'fast_fail'"
    ]


def test_an_undeclared_key_inside_an_observer_section_names_its_path():
    """The walk enters an optional observer section and names its dotted path."""
    warnings = _section_warnings({"observers": {"storage": {"no_such_key": 1}}})

    assert warnings == [
        "Unknown field 'no_such_key' in global configuration section "
        "'observers.storage'"
    ]


def test_declared_section_keys_are_not_warned():
    """Keys the sections declare add no warning."""
    warnings = _section_warnings(
        {"fast_fail": {"enabled": False}, "progress": {"use_emojis": False}}
    )

    assert warnings == []


def test_feature_levels_are_not_walked():
    """A feature level key is left to the feature registry's own check."""
    warnings = _section_warnings(
        {"logging": {"feature_levels": {"no_such_feature": "INFO"}}}
    )

    assert warnings == []


def test_an_undeclared_section_key_is_logged_once_per_section(config_lines):
    """The logger names the section and every undeclared key in one line."""
    GlobalConfigBuilder().build(
        {"progress": {"first_stray": 1, "second_stray": 2}}, resolve_env=False
    )

    lines = [line for line in config_lines if SECTION_LABEL in line]
    assert len(lines) == 1
    assert lines[0].startswith(
        "Unknown field(s) in global config section 'progress': "
        "['first_stray', 'second_stray']"
    )


def test_the_error_categories_example_sets_no_undeclared_section_key(config_lines):
    """The fast_fail, progress and paths sections of the example load clean."""
    ConfigurationManager().load_full_config(str(ERROR_CATEGORIES_EXAMPLE))

    assert [line for line in config_lines if SECTION_LABEL in line] == []

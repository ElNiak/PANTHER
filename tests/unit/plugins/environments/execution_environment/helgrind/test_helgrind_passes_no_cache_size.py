"""Helgrind's wrapper passes no --cache-size, an option Valgrind refuses.

Valgrind exits before it starts the service when it is given an option it does
not know, and --cache-size is one. No field feeds it: a config that sets
cache_size is accepted whatever the value, because the config classes keep the
keys they do not declare, but the key changes nothing in the command. Loading
such a file, as ``panther run`` does, logs that the field is unknown. On the
web app's config page, the check the Validate button runs warns about it; the
check on edits, Import and Save says nothing about it. conflict_cache_size is
another field, for an option Helgrind has, and still reaches the command.
"""

import logging
import shlex

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.components.validators import validate_config_dict
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (
    HelgrindEnvironment,
)

CONFIG_LOGGER = "panther.config"
REFUSED_OPTION = "--cache-size"


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def config_lines(monkeypatch, tmp_path):
    """Return the list of the lines the 'panther.config' logger emits.

    Loading reads a fresh HOME and a DOCKER_HOST nothing listens on, so it
    reads no user file and reaches no Docker daemon. The factory configures
    the logger first, since its first configuration clears the handlers a test
    attached before it.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    logger = LoggerFactory.get_logger(CONFIG_LOGGER)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _LineCollector()
    logger.addHandler(collector)
    yield collector.lines
    logger.removeHandler(collector)
    logger.setLevel(level)


def _command_words(output_dir, config):
    """Return the words of the wrapper command Helgrind builds from a config.

    Args:
        output_dir: The environment's output directory.
        config: The execution environment's config.

    Returns:
        list: The command, split as the shell splits it.
    """
    environment = HelgrindEnvironment(
        config, str(output_dir), "execution_environment", "helgrind", EventManager()
    )
    return shlex.split(environment.to_command(output_file="/tmp/helgrind.log"))


def _refused(words):
    """Return the words that pass the option Valgrind refuses.

    Args:
        words: The words of a command.

    Returns:
        list: The words that start with --cache-size.
    """
    return [word for word in words if word.startswith(REFUSED_OPTION)]


def _experiment(entry):
    """Return a one-test experiment with a server, a client and one environment.

    Args:
        entry: The execution environment entry.

    Returns:
        dict: The experiment, as its YAML file parses.
    """
    protocol = {"name": "quic", "version": "rfc9000"}
    implementation = {"name": "picoquic", "type": "iut"}
    return {
        "tests": [
            {
                "name": "helgrind cache size",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": dict(implementation),
                        "protocol": {**protocol, "role": "server"},
                    },
                    "client": {
                        "implementation": dict(implementation),
                        "protocol": {**protocol, "role": "client", "target": "server"},
                    },
                },
                "execution_environment": [entry],
            }
        ]
    }


def test_the_default_command_passes_no_cache_size(tmp_path):
    words = _command_words(tmp_path, HelgrindConfig())

    assert "--tool=helgrind" in words
    assert _refused(words) == []


def test_a_cache_size_changes_nothing_in_the_command(tmp_path):
    assert _command_words(tmp_path, HelgrindConfig(cache_size=64)) == _command_words(
        tmp_path, HelgrindConfig()
    )


@pytest.mark.parametrize("value", [64, "abc"], ids=["integer", "text"])
def test_a_file_that_sets_cache_size_loads_with_an_unknown_field_line(
    tmp_path, config_lines, value
):
    path = tmp_path / "experiment.yaml"
    entry = {"type": "helgrind", "cache_size": value, "conflict_cache_size": 5000000}
    path.write_text(yaml.safe_dump(_experiment(entry)), encoding="utf-8")

    _, experiment = ConfigurationManager().load_full_config(str(path))

    # Each line names the unknown keys first, then lists the valid fields. The
    # quotes tell cache_size from conflict_cache_size
    named = [
        line.split("Valid fields:")[0]
        for line in config_lines
        if line.startswith("Unknown field")
    ]
    assert [line for line in named if "'cache_size'" in line] != []
    assert [line for line in named if "'conflict_cache_size'" in line] == []
    [test] = experiment.tests
    [loaded] = test.execution_environment
    words = _command_words(tmp_path, loaded)
    assert "--conflict-cache-size=5000000" in words
    assert _refused(words) == []


def test_the_validate_buttons_check_warns_about_cache_size():
    result = validate_config_dict(_experiment({"type": "helgrind", "cache_size": 64}))

    assert result.errors == []
    assert (
        "Test 'helgrind cache size': Unknown field 'cache_size' in execution "
        "environment configuration"
    ) in [warning.message for warning in result.warnings]

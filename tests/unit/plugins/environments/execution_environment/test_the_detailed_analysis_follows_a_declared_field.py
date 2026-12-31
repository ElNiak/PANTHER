"""Strace's and Helgrind's detailed report follows a declared boolean field.

Each plugin adds a post-run step that writes a detailed report when its config
sets ``generate_detailed_analysis``. The field is declared on the plugin's
config class, so the loader keeps it without an unknown-field warning, the
schema shows it, and a value is read as pydantic's lax boolean: the strings
"false" and "no" turn the report off, while an empty value (None), a number
other than 0 and 1 and a string such as "maybe" are refused. Each environment
is set up through setup_environment with the real command builder, and the
post-run steps it generates are read back. One case loads a YAML through
ConfigurationManager, as ``panther run`` does, and reads the 'panther.config'
logger's lines: none of its unknown-field lines names the key, while a key the
class does not declare, set on the same entry, is named.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (
    HelgrindEnvironment,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

FIELD = "generate_detailed_analysis"
UNDECLARED = "not_a_declared_field"
CONFIG_LOGGER = "panther.config"

# (config class, environment class, type name, the detailed step's marker)
PLUGINS = [
    (StraceConfig, StraceEnvironment, "strace", "Detailed Strace Analysis"),
    (HelgrindConfig, HelgrindEnvironment, "helgrind", "Detailed Helgrind Analysis"),
]
PLUGIN_IDS = [name for _, _, name, _ in PLUGINS]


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


def _detailed_steps(
    output_dir, config_class, environment_class, name, marker, **fields
):
    """Set the environment up for one service; return its detailed post-run steps.

    Args:
        output_dir: The environment's output directory.
        config_class: The plugin's config class.
        environment_class: The plugin's environment class.
        name: The plugin's type name.
        marker: Text only the detailed step holds.
        **fields: Values the config is built with.

    Returns:
        list: The post-run commands that hold marker.
    """
    environment = environment_class(
        config_class(**fields),
        str(output_dir),
        "execution_environment",
        name,
        EventManager(),
    )
    service = SimpleNamespace(
        service_name="server",
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    environment.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="ts1",
        plugin_manager=MagicMock(),
    )
    return [c for c in service.run_cmd["post_run_cmds"] if marker in c]


def _write_experiment(tmp_path, entry):
    """Write a one-test experiment YAML whose execution environment is entry.

    Args:
        tmp_path: The folder the file is written in.
        entry: The execution environment entry.

    Returns:
        pathlib.Path: The written file.
    """
    test = {
        "name": "detailed analysis",
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
            }
        },
        "execution_environment": [entry],
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump({"tests": [test]}))
    return path


@pytest.mark.parametrize("plugin", PLUGINS, ids=PLUGIN_IDS)
def test_the_field_is_declared_and_off_by_default(plugin):
    config_class, _, name, _ = plugin

    assert config_class.check_extra_fields({"type": name, FIELD: True}) == []
    assert config_class.model_fields[FIELD].default is False
    assert FIELD in config_class.model_json_schema()["properties"]


@pytest.mark.parametrize(
    ("fields", "steps"),
    [
        ({}, 0),
        ({FIELD: True}, 1),
        ({FIELD: "true"}, 1),
        ({FIELD: "false"}, 0),
        ({FIELD: "no"}, 0),
    ],
    ids=["default", "true", "quoted-true", "quoted-false", "quoted-no"],
)
@pytest.mark.parametrize("plugin", PLUGINS, ids=PLUGIN_IDS)
def test_the_field_adds_the_detailed_step(tmp_path, plugin, fields, steps):
    assert len(_detailed_steps(tmp_path, *plugin, **fields)) == steps


@pytest.mark.parametrize("plugin", PLUGINS, ids=PLUGIN_IDS)
def test_a_quoted_no_is_read_as_false(plugin):
    config_class = plugin[0]

    assert config_class(**{FIELD: "no"}).generate_detailed_analysis is False


@pytest.mark.parametrize("value", [None, "maybe", 2], ids=["empty", "maybe", "two"])
@pytest.mark.parametrize("plugin", PLUGINS, ids=PLUGIN_IDS)
def test_a_value_that_is_not_a_boolean_is_refused(plugin, value):
    config_class = plugin[0]

    with pytest.raises(ValidationError, match=FIELD):
        config_class(**{FIELD: value})


@pytest.mark.parametrize("plugin", PLUGINS, ids=PLUGIN_IDS)
def test_the_loader_keeps_the_field_without_an_unknown_field_line(
    tmp_path, config_lines, plugin
):
    name = plugin[2]
    path = _write_experiment(tmp_path, {"type": name, FIELD: True, UNDECLARED: 1})

    _, experiment = ConfigurationManager().load_full_config(str(path))

    [test] = experiment.tests
    [entry] = test.execution_environment
    assert getattr(entry, FIELD) is True
    # Each line names the unknown keys first, then lists the valid fields
    named = [
        line.split("Valid fields:")[0]
        for line in config_lines
        if line.startswith("Unknown field")
    ]
    assert [line for line in named if UNDECLARED in line] != []
    assert [line for line in named if FIELD in line] == []

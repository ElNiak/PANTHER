"""An execution environment with ``enabled: false`` is left out of its test at load.

The config builder drops a disabled execution environment entry before the test
is built, so no reader of the test's execution_environment list sees it: setup
does not create it, and the refusal of execution environments that Localhost and
Shadow cannot apply does not count it. A network environment cannot be left
out, so ``enabled: false`` on one is refused at load. The configuration is
loaded through ConfigurationManager, as ``panther run`` loads it.
"""

import logging

import pytest
import yaml

from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.environment import NetworkEnvironmentConfig

TEST_NAME = "disabled environments"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # ConfigurationManager's plugin discovery asks the Docker daemon for its
    # version: a dead socket keeps it from reaching a live one.
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


def _experiment(network_environment, execution_entries):
    service = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000"},
    }
    return {
        "tests": [
            {
                "name": TEST_NAME,
                "network_environment": network_environment,
                "execution_environment": execution_entries,
                "services": {
                    "server": {
                        **service,
                        "protocol": {**service["protocol"], "role": "server"},
                    },
                    "client": {
                        **service,
                        "protocol": {
                            **service["protocol"],
                            "role": "client",
                            "target": "server",
                        },
                    },
                },
            }
        ]
    }


def _load(tmp_path, network_environment, execution_entries):
    config_path = tmp_path / "experiment.yaml"
    config_path.write_text(
        yaml.safe_dump(_experiment(network_environment, execution_entries))
    )
    _, experiment = ConfigurationManager().load_full_config(str(config_path))
    return experiment.tests[0]


def _types(test):
    return [entry.type for entry in test.execution_environment]


def test_a_disabled_entry_is_left_out_and_the_others_stay(tmp_path):
    test = _load(
        tmp_path,
        {"type": "docker_compose"},
        [{"type": "strace", "enabled": False}, {"type": "gperf_cpu"}],
    )

    assert _types(test) == ["gperf_cpu"]


@pytest.mark.parametrize(
    "enabled, kept",
    [(True, ["strace"]), ("false", []), ("no", []), (0, [])],
    ids=["true", "string-false", "string-no", "zero"],
)
def test_enabled_is_read_as_a_boolean(tmp_path, enabled, kept):
    test = _load(
        tmp_path, {"type": "docker_compose"}, [{"type": "strace", "enabled": enabled}]
    )

    assert _types(test) == kept


def test_a_disabled_entry_of_an_unregistered_type_is_left_out():
    experiment = ExperimentBuilder().build(
        _experiment(
            {"type": "docker_compose"},
            [{"type": "no_such_environment", "enabled": False}],
        )
    )

    assert _types(experiment.tests[0]) == []


def test_an_enabled_value_that_is_not_a_boolean_is_refused():
    with pytest.raises(ValueError, match="'no_such_environment' enabled"):
        ExperimentBuilder().build(
            _experiment(
                {"type": "docker_compose"},
                [{"type": "no_such_environment", "enabled": "sometimes"}],
            )
        )


def test_a_shadow_test_whose_only_entry_is_disabled_loads(tmp_path):
    test = _load(tmp_path, {"type": "shadow_ns"}, [{"type": "gdb", "enabled": False}])

    assert test.network_environment.type == "shadow_ns"
    assert _types(test) == []


def test_a_disabled_network_environment_is_refused_at_load(tmp_path):
    with pytest.raises(ValueError, match="network environment cannot be disabled"):
        _load(tmp_path, {"type": "docker_compose", "enabled": False}, [])


def test_the_network_environment_model_refuses_enabled_false():
    with pytest.raises(ValueError, match="network environment cannot be disabled"):
        NetworkEnvironmentConfig(type="docker_compose", enabled=False)

    assert NetworkEnvironmentConfig(type="docker_compose", enabled=True).enabled


class LineCatcher(logging.Handler):
    """Keep each record's level name and message."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))


def test_the_builder_logs_each_entry_it_leaves_out():
    builder = ExperimentBuilder()
    catcher = LineCatcher()
    level = builder.logger.level
    builder.logger.addHandler(catcher)
    builder.logger.setLevel(logging.DEBUG)
    try:
        builder.build(
            _experiment(
                {"type": "docker_compose"}, [{"type": "strace", "enabled": False}]
            )
        )
    finally:
        builder.logger.removeHandler(catcher)
        builder.logger.setLevel(level)

    assert (
        "INFO",
        f"Test '{TEST_NAME}' leaves out its execution environment 'strace': it sets "
        "enabled to false",
    ) in catcher.lines


def _schema_warnings(enabled):
    builder = ExperimentBuilder()
    builder.build(
        _experiment(
            {"type": "docker_compose"},
            [{"type": "no_such_environment", "enabled": enabled}],
        )
    )
    return [
        warning
        for warning in builder.context.warnings
        if "No registered config schema" in warning
    ]


def test_a_left_out_unregistered_entry_adds_no_schema_warning():
    assert _schema_warnings(False) == []


def test_a_kept_unregistered_entry_still_warns_that_it_has_no_schema():
    assert _schema_warnings(True) == [
        "Test 'disabled environments': No registered config schema for execution "
        "environment type 'no_such_environment', using base ExecutionEnvironmentConfig"
    ]


def test_the_enabled_field_says_what_false_does():
    properties = NetworkEnvironmentConfig.model_json_schema()["properties"]
    description = properties["enabled"]["description"]

    assert "execution environment" in description
    assert "left out of its test when the experiment's YAML is loaded" in description
    assert "built directly in Python keeps it" in description
    assert "refused at load" in description

"""The config builder refuses execution environments Localhost and Shadow cannot apply.

Neither localhost_single_container nor shadow_ns applies a test's execution
environments, so building an experiment refuses a test of theirs that declares
one, before any image is built. The check reads the network environment's config
class from the plugin registry: the plugin modules are imported here so that
they register, as ConfigurationManager's constructor makes them register in a
run.
"""

import importlib

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.manager import ConfigurationManager
from panther.core.exceptions.fast_fail import ConfigurationException
from panther.plugins.core.plugin_decorators import get_config_model

PLUGIN_MODULES = (
    "panther.plugins.environments.execution_environment.gdb.gdb",
    "panther.plugins.environments.execution_environment.strace.strace",
    "panther.plugins.environments.network_environment.docker_compose.docker_compose",
    "panther.plugins.environments.network_environment.localhost_single_container."
    "localhost_single_container",
    "panther.plugins.environments.network_environment.shadow_ns.shadow_ns",
)
for plugin_module in PLUGIN_MODULES:
    importlib.import_module(plugin_module)

TEST_NAME = "declares environments"


def _experiment(network_type, execution_types):
    return {
        "tests": [
            {
                "name": TEST_NAME,
                "network_environment": {"type": network_type},
                "execution_environment": [
                    {"type": execution_type} for execution_type in execution_types
                ],
                "services": {
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                    }
                },
            }
        ]
    }


def _write_experiment(tmp_path, network_type, execution_types):
    # A client beside the server satisfies the business rules, so without the
    # refusal the file loads and validates.
    config = _experiment(network_type, execution_types)
    config["tests"][0]["services"]["client"] = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {
            "name": "quic",
            "version": "rfc9000",
            "role": "client",
            "target": "server",
        },
    }
    config_path = tmp_path / "experiment.yaml"
    config_path.write_text(yaml.safe_dump(config))
    return config_path


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # ConfigurationManager's plugin discovery asks the Docker daemon for its
    # version: a dead socket keeps it from reaching a live one.
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


def test_the_network_environments_are_registered():
    # Without a registered class the builder refuses nothing, so the cases below
    # would pass without reading the class.
    for network_type in ("docker_compose", "localhost_single_container", "shadow_ns"):
        assert get_config_model(network_type) is not None, network_type


def test_shadow_with_gdb_is_refused_at_build():
    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder().build(_experiment("shadow_ns", ["gdb"]))

    message = (
        f"Test {TEST_NAME!r} declares execution environments gdb, which the "
        "shadow_ns network environment cannot apply: remove them from the test's "
        "execution_environment, or run it under docker_compose"
    )
    assert str(caught.value) == message
    assert caught.value.context["field"] == "execution_environment"
    assert caught.value.context["validation_error"] == (
        "shadow_ns applies no execution environment; declared: gdb"
    )
    # 'panther config validate --explain' lists the errors a context carries.
    assert caught.value.context["errors"] == [message]


def test_localhost_with_gdb_is_refused_at_build():
    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder().build(_experiment("localhost_single_container", ["gdb"]))

    assert caught.value.context["field"] == "execution_environment"
    assert str(caught.value) == (
        f"Test {TEST_NAME!r} declares execution environments gdb, which the "
        "localhost_single_container network environment cannot apply: remove them "
        "from the test's execution_environment, or run it under docker_compose"
    )


def test_shadow_names_its_incompatible_environments_apart_in_one_refusal():
    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder().build(_experiment("shadow_ns", ["strace", "gdb"]))

    assert caught.value.context["field"] == "execution_environment"
    assert str(caught.value) == (
        f"Test {TEST_NAME!r} declares execution environments strace, which the "
        "shadow_ns network environment lists as incompatible (incompatibility: "
        "strace, gperf_cpu, gperf_heap), and gdb, which the shadow_ns network "
        "environment cannot apply: remove them from the test's "
        "execution_environment, or run it under docker_compose"
    )
    assert caught.value.context["validation_error"] == (
        "shadow_ns applies no execution environment; declared: strace, gdb"
    )


def test_shadow_names_a_misspelt_type_as_unknown():
    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder().build(_experiment("shadow_ns", ["gdb", "gdbb"]))

    assert str(caught.value) == (
        f"Test {TEST_NAME!r} declares execution environments gdb, an unknown "
        "type 'gdbb', which the shadow_ns network environment cannot apply: "
        "remove them from the test's execution_environment, or run it under "
        "docker_compose"
    )


def test_shadow_names_a_type_registered_for_another_plugin_kind_as_unknown():
    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder().build(_experiment("shadow_ns", ["docker_compose"]))

    assert str(caught.value) == (
        f"Test {TEST_NAME!r} declares execution environments an unknown type "
        "'docker_compose', which the shadow_ns network environment cannot apply: "
        "remove them from the test's execution_environment, or run it under "
        "docker_compose"
    )


def test_a_type_declared_twice_under_shadow_is_refused_as_repeated():
    # The test's own check reads the list before the network environment does.
    with pytest.raises(ValueError) as caught:
        ExperimentBuilder().build(_experiment("shadow_ns", ["gdbb", "gdbb", "gdb"]))

    assert (
        f"Test {TEST_NAME!r} lists a type more than once in its "
        "execution_environment: 'gdbb' at positions 1 and 2 (counting enabled "
        "entries only)"
    ) in str(caught.value)


def test_shadow_names_once_a_type_repeated_by_an_in_place_change():
    # Loading refuses a repeated type first; a list changed in place reaches
    # the builder's own refusal with it.
    [test] = ExperimentBuilder().build(_experiment("docker_compose", ["gdb"])).tests
    [shadow] = ExperimentBuilder().build(_experiment("shadow_ns", [])).tests
    shadow.execution_environment.extend(test.execution_environment * 2)
    assert [entry.type for entry in shadow.execution_environment] == ["gdb", "gdb"]

    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder()._refuse_unappliable_execution_environments(shadow)

    assert str(caught.value) == (
        f"Test {TEST_NAME!r} declares execution environments gdb, which the "
        "shadow_ns network environment cannot apply: remove them from the test's "
        "execution_environment, or run it under docker_compose"
    )
    assert caught.value.context["validation_error"] == (
        "shadow_ns applies no execution environment; declared: gdb"
    )


def test_shadow_names_its_three_groups_in_one_refusal():
    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder().build(_experiment("shadow_ns", ["strace", "gdb", "gdbb"]))

    assert str(caught.value) == (
        f"Test {TEST_NAME!r} declares execution environments strace, which the "
        "shadow_ns network environment lists as incompatible (incompatibility: "
        "strace, gperf_cpu, gperf_heap), and gdb, an unknown type 'gdbb', which "
        "the shadow_ns network environment cannot apply: remove them from the "
        "test's execution_environment, or run it under docker_compose"
    )


def test_localhost_names_a_lone_misspelt_type_as_unknown():
    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder().build(_experiment("localhost_single_container", ["gdbb"]))

    assert str(caught.value) == (
        f"Test {TEST_NAME!r} declares execution environments an unknown type "
        "'gdbb', which the localhost_single_container network environment cannot "
        "apply: remove them from the test's execution_environment, or run it under "
        "docker_compose"
    )


def test_shadow_names_unknown_types_apart_from_its_incompatible_group():
    with pytest.raises(ConfigurationException) as caught:
        ExperimentBuilder().build(
            _experiment("shadow_ns", ["gdbb", "strace", "stracee"])
        )

    assert str(caught.value) == (
        f"Test {TEST_NAME!r} declares execution environments strace, which the "
        "shadow_ns network environment lists as incompatible (incompatibility: "
        "strace, gperf_cpu, gperf_heap), and unknown types 'gdbb', 'stracee', "
        "which the shadow_ns network environment cannot apply: remove them from "
        "the test's execution_environment, or run it under docker_compose"
    )


def test_docker_compose_with_gdb_builds():
    experiment = ExperimentBuilder().build(_experiment("docker_compose", ["gdb"]))

    assert [entry.type for entry in experiment.tests[0].execution_environment] == [
        "gdb"
    ]


def test_shadow_without_execution_environments_builds():
    experiment = ExperimentBuilder().build(_experiment("shadow_ns", []))

    assert experiment.tests[0].network_environment.type == "shadow_ns"


def test_loading_the_file_refuses_shadow_with_gdb(tmp_path):
    config = _experiment("shadow_ns", ["gdb"])
    config["logging"] = {"level": "ERROR"}
    config["paths"] = {"output_dir": str(tmp_path / "outputs")}
    config_path = tmp_path / "experiment.yaml"
    config_path.write_text(yaml.safe_dump(config))

    with pytest.raises(ConfigurationException) as caught:
        ConfigurationManager().load_full_config(str(config_path))

    assert caught.value.context["field"] == "execution_environment"
    assert "gdb, which the shadow_ns network environment cannot apply" in str(
        caught.value
    )


def test_loading_the_experiment_refuses_shadow_with_gdb(tmp_path):
    config_path = _write_experiment(tmp_path, "shadow_ns", ["gdb"])

    with pytest.raises(ConfigurationException) as caught:
        ConfigurationManager().load_experiment_config(str(config_path))

    assert caught.value.context["field"] == "execution_environment"
    assert "gdb, which the shadow_ns network environment cannot apply" in str(
        caught.value
    )


def test_config_validate_exits_non_zero_on_shadow_with_gdb(tmp_path):
    config_path = _write_experiment(tmp_path, "shadow_ns", ["gdb"])

    result = CliRunner().invoke(
        cli, ["config", "validate", "--config", str(config_path)]
    )

    assert result.exit_code != 0, result.output
    assert "gdb, which the shadow_ns network environment cannot apply" in (
        result.output
    )
    assert "Configuration schema is valid" not in result.output


def test_config_validate_explain_suggests_the_refusals_fix(tmp_path):
    config_path = _write_experiment(tmp_path, "shadow_ns", ["gdb"])

    result = CliRunner().invoke(
        cli, ["config", "validate", "--config", str(config_path), "--explain"]
    )

    assert result.exit_code != 0, result.output
    assert (
        f"Fix: Test {TEST_NAME!r} declares execution environments gdb, which the "
        "shadow_ns network environment cannot apply" in result.output
    )
    assert "Check configuration syntax and field values" not in result.output

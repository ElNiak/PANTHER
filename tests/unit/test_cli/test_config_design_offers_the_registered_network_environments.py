"""`panther config design` offers the network environments a plugin registers.

The prompt's list is written out in the command; these tests check it against
the plugin registry, and check that the command's help and the network
environment model's schema description name the same environments.
"""

import re
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

import panther.plugins.environments as environments_package
from panther.cli.core.main import cli
from panther.config.core.models.environment import NetworkEnvironmentConfig
from panther.plugins.core.plugin_decorators import list_all_decorated_plugins
from panther.plugins.core.plugin_discovery import PluginDiscovery

PROMPT = (
    "Network environment type (docker_compose, localhost_single_container, "
    "shadow_ns) [docker_compose]"
)


@pytest.fixture
def runner():
    return CliRunner()


def _design_quick(runner, out, environment):
    return runner.invoke(
        cli,
        ["config", "design", "--output", str(out), "--quick"],
        input=f"T\nD\n{environment}\n",
    )


@pytest.mark.parametrize(
    "environment", ["docker_compose", "localhost_single_container", "shadow_ns"]
)
def test_design_writes_each_registered_network_environment(
    runner, tmp_path, environment
):
    out = tmp_path / "design.yaml"

    result = _design_quick(runner, out, environment)

    assert result.exit_code == 0, result.output
    assert PROMPT in result.output
    test = yaml.safe_load(out.read_text())["tests"][0]
    assert test["network_environment"] == {"type": environment}


def test_design_refuses_localhost_which_no_plugin_registers(runner, tmp_path):
    out = tmp_path / "design.yaml"

    result = _design_quick(runner, out, "localhost")

    assert "'localhost' is not one of" in result.output
    assert not out.exists()


def test_design_offers_exactly_the_registered_network_environments(runner, tmp_path):
    PluginDiscovery(
        plugin_directories=[str(Path(environments_package.__file__).parent)]
    ).scan_and_import_plugins()
    registered = sorted(
        manifest.name
        for manifest in list_all_decorated_plugins()
        if manifest.type.value == "network_environment"
    )

    result = _design_quick(runner, tmp_path / "design.yaml", "docker_compose")

    assert result.exit_code == 0, result.output
    assert (
        "Network environment type (" + ", ".join(registered) + ") [docker_compose]"
    ) in result.output


def test_design_help_names_the_environments_on_lines_of_at_most_80_columns(runner):
    result = runner.invoke(cli, ["config", "design", "--help"])

    assert result.exit_code == 0, result.output
    assert "localhost_single_container or shadow_ns" in result.output
    # No bare 'localhost', which no plugin registers
    assert re.search(r"\blocalhost\b", result.output) is None
    assert max(len(line) for line in result.output.splitlines()) <= 80


def test_the_network_environment_schema_names_the_registered_environments():
    description = NetworkEnvironmentConfig.model_json_schema()["description"]

    for name in ["docker_compose", "localhost_single_container", "shadow_ns"]:
        assert f"``{name}``" in description
    assert "``localhost``" not in description
    assert "no containerization" not in description

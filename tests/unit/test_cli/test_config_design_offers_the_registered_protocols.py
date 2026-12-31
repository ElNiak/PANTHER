"""`panther config design` offers the protocols the plugin registry holds."""

from unittest.mock import patch

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.plugins.core.plugin_decorators import get_protocol_plugins

REGISTRY_GETTER = "panther.plugins.core.plugin_decorators.get_protocol_plugins"


@pytest.fixture
def runner():
    return CliRunner()


def _design(runner, out, protocol, version=("",)):
    """Answer every prompt; version is empty for a protocol that has none."""
    answers = [
        "T",
        "D",
        "docker_compose",
        "1",
        "60",
        protocol,
        *version,
        "frr_bgp",
        "frr_bgp",
        "y",
    ]
    return runner.invoke(
        cli,
        ["config", "design", "--output", str(out)],
        input="\n".join(answers) + "\n",
    )


def test_design_writes_a_registered_protocol(runner, tmp_path):
    out = tmp_path / "design.yaml"

    result = _design(runner, out, "bgp")

    assert result.exit_code == 0, result.output
    names = sorted({meta["name"] for _, meta in get_protocol_plugins().values()})
    assert "bgp" in names
    assert "minip" in names
    assert "http" not in names
    assert "tcp" not in names
    assert "Protocol (" + ", ".join(names) + ") [quic]" in result.output
    services = yaml.safe_load(out.read_text())["tests"][0]["services"]
    assert services["server"]["protocol"]["name"] == "bgp"
    assert services["client"]["protocol"]["name"] == "bgp"


def test_design_refuses_an_unregistered_protocol(runner, tmp_path):
    out = tmp_path / "design.yaml"

    result = _design(runner, out, "tcp")

    assert "is not one of" in result.output
    assert not out.exists()


def test_design_refuses_http_which_no_plugin_registers(runner, tmp_path):
    out = tmp_path / "design.yaml"

    result = _design(runner, out, "http")

    assert "is not one of" in result.output
    assert not out.exists()


def test_design_stops_when_no_protocol_is_registered(runner, tmp_path):
    out = tmp_path / "design.yaml"

    with patch(REGISTRY_GETTER, return_value={}):
        result = _design(runner, out, "quic")

    assert result.exit_code == 1, result.output
    assert (
        "No protocol plugin is registered under panther/plugins/protocols"
        in result.output
    )
    assert not out.exists()


def test_design_defaults_to_the_first_protocol_without_quic(runner, tmp_path):
    out = tmp_path / "design.yaml"
    registry = {
        "bgp": (object, {"name": "bgp"}),
        "minip": (object, {"name": "minip"}),
    }

    with patch(REGISTRY_GETTER, return_value=registry):
        result = _design(runner, out, "", version=())

    assert result.exit_code == 0, result.output
    assert "Protocol (bgp, minip) [bgp]" in result.output
    services = yaml.safe_load(out.read_text())["tests"][0]["services"]
    assert services["server"]["protocol"]["name"] == "bgp"
    assert services["client"]["protocol"]["name"] == "bgp"

"""``panther config design`` proposes what fits the protocol and the environment.

The protocol is asked for before the implementations. Its version is one that
its plugin registers, and each implementation's default is one that is
registered for it, or for Shadow under ``shadow_ns``.
"""

from unittest.mock import patch

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli

PROTOCOL_GETTER = "panther.plugins.core.plugin_decorators.get_protocol_plugins"
ENVIRONMENTS = ["docker_compose", "localhost_single_container", "shadow_ns"]


def _design(out, *answers, options=()):
    """Answer the prompts, an empty answer taking the default, and save."""
    result = CliRunner().invoke(
        cli,
        ["config", "design", "--output", str(out), *options],
        input="".join(f"{answer}\n" for answer in answers),
    )
    assert result.exit_code == 0, result.output
    return result


def _written(out):
    """Return each service's implementation, protocol and protocol version."""
    (test,) = yaml.safe_load(out.read_text())["tests"]
    return [
        (
            service["implementation"]["name"],
            service["protocol"]["name"],
            service["protocol"].get("version"),
        )
        for service in test["services"].values()
    ]


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize(
    ("protocol", "implementation", "version"),
    [
        ("bgp", "frr_bgp", "rfc4271"),
        ("minip", "ping_pong", "functional"),
        ("quic", "picoquic", "rfc9000"),
    ],
)
def test_every_default_fits_the_chosen_protocol(
    tmp_path, environment, protocol, implementation, version
):
    """The file names them for both services, and is a valid configuration."""
    if (protocol, environment) == ("quic", "shadow_ns"):
        implementation = "picoquic_shadow"
    out = tmp_path / "out.yaml"

    result = _design(out, "", "", environment, "", "", protocol, "", "", "", "y")

    (asked,) = (
        line for line in result.output.splitlines() if "Protocol version" in line
    )
    assert f"[{version}]" in asked
    assert f"Server implementation [{implementation}]" in result.output
    assert f"Client implementation [{implementation}]" in result.output
    assert _written(out) == [(implementation, protocol, version)] * 2
    checked = CliRunner().invoke(cli, ["config", "validate", "--config", str(out)])
    assert checked.exit_code == 0, checked.output


def test_a_version_and_implementations_that_are_typed_are_written(tmp_path):
    """A default is only a default, and any implementation's name is taken."""
    out = tmp_path / "out.yaml"

    _design(out, "", "", "", "", "", "quic", "draft29", "aioquic", "mine", "y")

    assert _written(out) == [
        ("aioquic", "quic", "draft29"),
        ("mine", "quic", "draft29"),
    ]


def test_a_version_the_protocol_does_not_register_is_asked_for_again(tmp_path):
    """The prompt lists the registered ones."""
    out = tmp_path / "out.yaml"

    result = _design(out, "", "", "", "", "", "bgp", "rfc9000", "rfc4271", "", "", "y")

    assert "'rfc9000' is not 'rfc4271'" in result.output
    assert _written(out) == [("frr_bgp", "bgp", "rfc4271")] * 2


def test_a_protocol_without_versions_is_written_without_one(tmp_path):
    """No version is asked for, and the file holds no empty one."""
    out = tmp_path / "out.yaml"

    with patch(PROTOCOL_GETTER, return_value={"bgp": (object, {"name": "bgp"})}):
        result = _design(out, "", "", "", "", "", "bgp", "", "", "y")

    assert "Protocol version" not in result.output
    assert "version" not in out.read_text()
    assert _written(out) == [("frr_bgp", "bgp", None)] * 2


def test_a_protocol_no_implementation_supports_gets_no_default(tmp_path):
    """The name has to be typed: an empty answer is asked for again."""
    out = tmp_path / "out.yaml"

    with patch(PROTOCOL_GETTER, return_value={"new": (object, {"name": "new"})}):
        result = _design(out, "", "", "", "", "", "new", "", "mine", "mine", "y")

    assert "Server implementation: " in result.output
    assert _written(out) == [("mine", "new", None)] * 2


@pytest.mark.parametrize(
    ("environment", "implementation"),
    zip(ENVIRONMENTS, ["picoquic", "picoquic", "picoquic_shadow"]),
)
def test_the_quick_design_fits_the_environment(tmp_path, environment, implementation):
    """It asks for neither, and writes no version."""
    out = tmp_path / "out.yaml"

    result = _design(out, "", "", environment, options=["--quick"])

    assert "implementation" not in result.output
    assert _written(out) == [(implementation, "quic", None)] * 2

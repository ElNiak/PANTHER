"""A failed experiment validation raises ConfigurationError carrying its errors."""

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.config import ConfigurationManager
from panther.core.exceptions.experiment_exceptions import ConfigurationError
from panther.core.exceptions.fast_fail import ErrorSeverity

SERVER = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "role": "server"},
}

CONFLICT = (
    "tests.t1.services.server_b.ports - Port 4443/tcp already used by "
    "service server_a in the same test"
)

PORT_CONFLICT_YAML = """tests:
  - name: t1
    network_environment:
      type: docker_compose
    services:
      server_a:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
        ports:
          - "4443:4443"
      server_b:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
        ports:
          - "4443:4444"
"""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _experiment(services):
    return {
        "tests": [
            {
                "name": "t1",
                "network_environment": {"type": "docker_compose"},
                "services": services,
            }
        ]
    }


def test_a_port_conflict_raises_configuration_error_with_the_conflict():
    config = _experiment(
        {
            "server_a": {**SERVER, "ports": ["4443:4443"]},
            "server_b": {**SERVER, "ports": ["4443:4444"]},
        }
    )

    with pytest.raises(ConfigurationError) as caught:
        ConfigurationManager().load_experiment_config(config, validate=True)

    error = caught.value
    assert error.severity is ErrorSeverity.CRITICAL
    assert error.context["stage"] == "early_port"
    assert any(CONFLICT in item for item in error.context["errors"])
    assert CONFLICT in str(error)


def test_a_broken_business_rule_raises_configuration_error_with_the_rule():
    config = _experiment({"server": dict(SERVER)})

    with pytest.raises(ConfigurationError) as caught:
        ConfigurationManager().load_experiment_config(config, validate=True)

    error = caught.value
    assert error.severity is ErrorSeverity.CRITICAL
    assert error.context["stage"] == "business_rules"
    rule = "At least 2 services must be defined (found 1)"
    assert any(rule in item for item in error.context["errors"])
    assert rule in str(error)


def _validate(tmp_path, *options, text=PORT_CONFLICT_YAML):
    path = tmp_path / "experiment.yaml"
    path.write_text(text)
    return CliRunner().invoke(
        cli, ["config", "validate", "--config", str(path), *options]
    )


def test_config_validate_prints_the_port_conflict(tmp_path):
    result = _validate(tmp_path)

    assert result.exit_code != 0
    assert "Configuration validation failed: Port validation failed" in result.output
    assert CONFLICT in result.output


def test_config_validate_explain_suggests_fixing_the_port_conflict(tmp_path):
    result = _validate(tmp_path, "--explain")

    assert result.exit_code != 0
    assert f"Fix: ERROR: {CONFLICT}" in result.output


@pytest.mark.parametrize(
    ("text", "field"),
    [
        ("tests: 5\n", "tests"),
        (
            PORT_CONFLICT_YAML.replace(
                'ports:\n          - "4443:4443"', "ports: 4443"
            ),
            "ports",
        ),
    ],
    ids=["tests", "ports"],
)
def test_config_validate_names_a_value_that_is_not_a_list(tmp_path, text, field):
    result = _validate(tmp_path, text=text)

    assert result.exit_code != 0
    assert f"{field}\n  Input should be a valid list" in result.output

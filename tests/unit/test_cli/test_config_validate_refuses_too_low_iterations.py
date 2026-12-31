"""A count below 1 or a pause below 0 of the iterations environment is refused.

The iterations execution environment starts one service's command several times
in its container. A count of 0 would still run it once, and a negative pause
would be none, so both are refused when the file is loaded, by name. The
``iterations`` line of a test is another setting, with a limit of its own.
"""

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.config.core.manager import ConfigurationManager

COUNT = "iterations"
PAUSE = "delay_between_iterations"


def experiment(**entry):
    """Return an experiment whose test has one iterations environment.

    Args:
        **entry: The keys of the environment's entry, beside its type.

    Returns:
        dict: The experiment, as its YAML file gives it.
    """

    def service(**protocol):
        return {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", **protocol},
        }

    return {
        "tests": [
            {
                "name": "t1",
                "network_environment": {"type": "docker_compose"},
                "execution_environment": [{"type": "iterations", **entry}],
                "services": {
                    "server": service(role="server"),
                    "client": service(role="client", target="server"),
                },
            }
        ]
    }


@pytest.fixture(autouse=True)
def _host(tmp_path, monkeypatch):
    """Keep HOME in tmp_path and name a Docker socket that does not exist."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def validate(tmp_path):
    """Return a function that runs `config validate` on an experiment."""

    def run(config):
        path = tmp_path / "experiment.yaml"
        path.write_text(yaml.safe_dump(config))
        return CliRunner().invoke(cli, ["config", "validate", "--config", str(path)])

    return run


REFUSED = [
    pytest.param(COUNT, 0, "1 or more, not 0", id="count-0"),
    pytest.param(COUNT, -1, "1 or more, not -1", id="count-negative"),
    pytest.param(COUNT, "0", "1 or more, not '0'", id="count-text-0"),
    pytest.param(COUNT, 0.0, "1 or more, not 0.0", id="count-float-0"),
    pytest.param(PAUSE, -1, "0 or more seconds, not -1", id="pause-negative"),
    pytest.param(PAUSE, "-3", "0 or more seconds, not '-3'", id="pause-text"),
    pytest.param(PAUSE, -2.0, "0 or more seconds, not -2.0", id="pause-float"),
]


@pytest.mark.parametrize("setting, value, limit", REFUSED)
def test_validate_refuses_the_value_by_name(validate, setting, value, limit):
    result = validate(experiment(**{setting: value}))

    assert result.exit_code == 1, result.output
    refusal = f"{setting} of the iterations environment must be {limit}"
    assert refusal in result.output, result.output


@pytest.mark.parametrize("setting, value, limit", REFUSED)
def test_the_loader_refuses_the_value_by_name(setting, value, limit):
    refusal = f"{setting} of the iterations environment must be {limit}"

    with pytest.raises(ValueError, match=refusal):
        ConfigurationManager().load_experiment_config(experiment(**{setting: value}))


@pytest.mark.parametrize(
    "given, count, pause",
    [
        pytest.param({}, 1, 0, id="neither-given"),
        pytest.param({COUNT: 1, PAUSE: 0}, 1, 0, id="lowest"),
        pytest.param({COUNT: "3", PAUSE: "2"}, 3, 2, id="text"),
        pytest.param({COUNT: 3.0, PAUSE: 2.0}, 3, 2, id="whole-floats"),
        pytest.param({COUNT: 1000, PAUSE: 3600}, 1000, 3600, id="large"),
    ],
)
def test_a_value_in_range_loads_as_its_number(validate, given, count, pause):
    result = validate(experiment(**given))
    loaded = ConfigurationManager().load_experiment_config(experiment(**given))

    assert result.exit_code == 0, result.output
    [entry] = loaded.tests[0].execution_environment
    assert (entry.iterations, entry.delay_between_iterations) == (count, pause)

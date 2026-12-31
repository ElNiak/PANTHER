"""`panther config validate` refuses a YAML true or false in an integer field.

Without the refusal a boolean loads as 1 or 0, so ``timeout: true`` would run
with a one-second timeout. Each row puts a boolean in one integer field of a
global section, a service, a plugin's config, an environment, the steps or the
test, and the refusal names the field.
"""

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli

SERVER_HEAD = """      server:
        implementation:
          name: {server}
          type: iut
        protocol:
          name: quic
          role: server
"""
CLIENT = """      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: client
          target: server
"""


def experiment_yaml(
    global_text="",
    test_text="",
    network_text="",
    server_text="",
    server="picoquic",
):
    """Return an experiment YAML with one test of two services.

    Args:
        global_text: Global sections, written before the tests.
        test_text: Keys of the test, indented under it.
        network_text: Keys of the network environment, indented under it.
        server_text: Keys of the server service, indented under it.
        server: Implementation name of the server.

    Returns:
        The YAML text.
    """
    return (
        global_text
        + "tests:\n  - name: t1\n"
        + test_text
        + "    network_environment:\n      type: docker_compose\n"
        + network_text
        + "    services:\n"
        + SERVER_HEAD.format(server=server)
        + server_text
        + CLIENT
    )


@pytest.fixture
def validate(tmp_path, monkeypatch):
    """Run `config validate` on a YAML text, with HOME in tmp_path.

    Args:
        tmp_path: Folder of the YAML file and of HOME.
        monkeypatch: Sets HOME and DOCKER_HOST for the run.

    Returns:
        A function that takes the YAML text and returns the click Result.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")

    def run(text):
        path = tmp_path / "experiment.yaml"
        path.write_text(text)
        return CliRunner().invoke(cli, ["config", "validate", "--config", str(path)])

    return run


def test_a_valid_config_passes(validate):
    result = validate(experiment_yaml())

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    "text, refusal",
    [
        (
            experiment_yaml(
                global_text="fast_fail:\n  timeout_cascade_threshold: true\n"
            ),
            "timeout_cascade_threshold must be a number, got True",
        ),
        (
            experiment_yaml(
                global_text="docker:\n  user_mapping:\n    custom_uid: false\n"
            ),
            "custom_uid must be a number, got False",
        ),
        (
            experiment_yaml(server_text="        timeout: true\n"),
            "timeout must be a number, got True",
        ),
        (
            experiment_yaml(server_text="        network:\n          port: true\n"),
            "port must be a number, got True",
        ),
        (
            experiment_yaml(network_text="      deploy_timeout: true\n"),
            "deploy_timeout must be a number, got True",
        ),
        (
            experiment_yaml(
                test_text=(
                    "    execution_environment:\n"
                    "      - type: iterations\n"
                    "        iterations: false\n"
                )
            ),
            "iterations must be a number, got False",
        ),
        (
            experiment_yaml(test_text="    steps:\n      wait: true\n"),
            "wait must be a number, got True",
        ),
        (
            experiment_yaml(test_text="    iterations: true\n"),
            "iterations must be a number, got True",
        ),
        (
            experiment_yaml(
                server="lsquic", server_text="        idle_timeout: true\n"
            ),
            "idle_timeout must be a number, got True",
        ),
    ],
    ids=[
        "fast-fail-threshold-true",
        "docker-uid-false",
        "service-timeout-true",
        "service-port-true",
        "compose-deploy-timeout-true",
        "iterations-false",
        "steps-wait-true",
        "test-iterations-true",
        "lsquic-idle-timeout-true",
    ],
)
def test_a_boolean_in_an_integer_field_fails_validation(validate, text, refusal):
    result = validate(text)

    assert result.exit_code != 0
    assert refusal in result.output, result.output

"""`panther config validate` refuses the observer values `panther run` refuses.

validate checks the tests section (early port check, schema, business rules)
and the global sections, observers included, that `panther run`'s loader
builds. A config either check refuses fails validation and exits non-zero.
"""

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli

SERVER = """      server:
        implementation:
          name: picoquic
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
TESTS_HEADER = (
    "tests:\n  - name: t1\n    network_environment:\n"
    "      type: docker_compose\n    services:\n"
)
TESTS = TESTS_HEADER + SERVER + CLIENT
GLOBAL_FAILURE = "Configuration validation failed: Failed to build global configuration"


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
    result = validate(TESTS)

    assert result.exit_code == 0, result.output
    assert "Configuration schema is valid" in result.output


@pytest.mark.parametrize(
    "observers, refusal",
    [
        (
            "  metrics:\n    percentiles: [50, 150]\n",
            "each percentile must be from 0 to 100, got 150",
        ),
        (
            "  metrics:\n    percentiles: [50, true]\n",
            "each percentile must be a number, got True",
        ),
        (
            "  logger:\n    max_file_size: 10 megs\n",
            "max_file_size must be a whole number of bytes",
        ),
        (
            "  storage:\n    max_storage_size: -1\n",
            "Input should be greater than or equal to 0",
        ),
        (
            "  storage:\n    batch_size: true\n",
            "batch_size must be a number, got True",
        ),
        (
            "  logger:\n    priority: false\n",
            "priority must be a number, got False",
        ),
    ],
    ids=[
        "percentile-150",
        "percentile-true",
        "max-file-size-text",
        "negative-storage-cap",
        "batch-size-true",
        "priority-false",
    ],
)
def test_an_observer_value_run_refuses_fails_validation(validate, observers, refusal):
    result = validate("observers:\n" + observers + TESTS)

    assert result.exit_code != 0
    assert GLOBAL_FAILURE in result.output, result.output
    # The validator's own text follows the failure line, never the bare key
    assert refusal in result.output.split(GLOBAL_FAILURE, 1)[1]
    assert "Configuration schema is valid" not in result.output


@pytest.mark.parametrize(
    "text, refusal",
    [
        (
            TESTS_HEADER
            + SERVER
            + '        ports:\n          - "4443:4443"\n'
            + CLIENT
            + '        ports:\n          - "4443:4443"\n',
            "Port 4443/tcp already used by service server",
        ),
        (TESTS_HEADER + SERVER, "At least 2 services must be defined"),
    ],
    ids=["port-conflict", "one-service"],
)
def test_a_tests_section_error_still_fails_validation(validate, text, refusal):
    # run's loader alone accepts both configs: validate still checks the tests
    # section with the experiment loader's early port check and business rules
    result = validate(text)

    assert result.exit_code != 0
    assert "Configuration validation failed" in result.output
    assert refusal in result.output

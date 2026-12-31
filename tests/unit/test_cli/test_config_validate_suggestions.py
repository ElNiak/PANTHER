"""`panther config validate --explain` tailors its suggestions to the file it read."""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.config import ConfigurationManager
from panther.core.exceptions.experiment_exceptions import ConfigurationError

SERVER = """      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
"""


@pytest.fixture
def runner():
    return CliRunner()


def _explain(runner, tmp_path, text):
    path = tmp_path / "experiment.yaml"
    path.write_text(text)
    return runner.invoke(
        cli, ["config", "validate", "--config", str(path), "--explain"]
    )


def test_a_misspelt_tests_key_gets_a_did_you_mean(runner, tmp_path):
    result = _explain(
        runner,
        tmp_path,
        "tset:\n  - name: t1\n    network_environment:\n      type: docker_compose\n"
        "    services:\n" + SERVER,
    )

    assert result.exit_code != 0
    assert "Unknown top-level key 'tset'; did you mean 'tests'?" in result.output
    assert "Add a top-level tests: list with at least one test" in result.output


def test_a_schema_error_quotes_the_value_found(runner, tmp_path):
    result = _explain(
        runner,
        tmp_path,
        "tests:\n  - name: t1\n    iterations: many\n    network_environment:\n"
        "      type: docker_compose\n    services:\n" + SERVER,
    )

    assert result.exit_code != 0
    assert "Fix iterations: Input should be a valid integer" in result.output
    assert "(found 'many')" in result.output


def test_the_errors_an_exception_carries_are_listed(runner, tmp_path):
    error = ConfigurationError(
        "Configuration validation failed with 1 error(s)",
        context={"errors": ["Service 'server' publishes port 4443 twice"]},
    )
    with patch.object(
        ConfigurationManager, "load_and_validate_experiment_config", side_effect=error
    ):
        result = _explain(
            runner,
            tmp_path,
            "tests:\n  - name: t1\n    network_environment:\n"
            "      type: docker_compose\n    services:\n" + SERVER,
        )

    assert result.exit_code != 0
    assert "Fix: Service 'server' publishes port 4443 twice" in result.output
    assert "Check configuration syntax and field values" not in result.output


def test_an_error_with_nothing_to_tailor_gets_the_generic_hints(runner, tmp_path):
    error = ValueError("Port check failed before config instantiation")
    with patch.object(
        ConfigurationManager, "load_and_validate_experiment_config", side_effect=error
    ):
        result = _explain(
            runner,
            tmp_path,
            "tests:\n  - name: t1\n    network_environment:\n"
            "      type: docker_compose\n    services:\n" + SERVER,
        )

    assert result.exit_code != 0
    assert "Port check failed" in result.output
    assert "Check configuration syntax and field values" in result.output
    assert "Unknown top-level key" not in result.output
    assert "Fix" not in result.output

"""``panther run --test NAME`` runs one test of the configuration.

The configuration is loaded as a run loads it; only the experiment manager is
replaced, so nothing is built or started. An unknown name stops the run before
the experiment manager exists and lists the names the configuration holds.
"""

import importlib
from unittest import mock

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands.run import run

# ``panther run`` imports ExperimentManager from experiment_manager during the run,
# so a test that replaces the class patches that module.
EXPERIMENT_MANAGER_MODULE = importlib.import_module("panther.core.experiment_manager")
RUN_MODULE = importlib.import_module("panther.cli.commands.run")

TEST_NAMES = ("first handshake", "second handshake")


def quic_test(name: str) -> dict:
    """Return a picoquic server and client test called ``name``.

    Args:
        name: The test's name.

    Returns:
        One raw test configuration.
    """
    return {
        "name": name,
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
            },
            "client": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "client", "target": "server"},
            },
        },
    }


@pytest.fixture
def config_file(tmp_path):
    """Write a configuration holding the two tests of ``TEST_NAMES``."""
    path = tmp_path / "two_tests.yaml"
    path.write_text(yaml.safe_dump({"tests": [quic_test(n) for n in TEST_NAMES]}))
    return path


def invoke_run(config_file, tmp_path, *extra):
    """Run ``panther run`` on ``config_file`` with the experiment manager mocked.

    Args:
        config_file: The configuration to run.
        tmp_path: Directory for the run's outputs.
        *extra: Further command-line arguments.

    Returns:
        The click result, the mock that stood in for ``ExperimentManager``, and
        the text of every error message the run printed.
    """
    with (
        mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager,
        mock.patch.object(RUN_MODULE, "error_message") as errors,
    ):
        # Every test the run was given passes
        experiment_manager = manager.return_value.__enter__.return_value
        experiment_manager.run_tests.return_value = True
        experiment_manager.passed_test_count = 1
        experiment_manager.failed_test_count = 0
        result = CliRunner().invoke(
            run,
            ["--config", str(config_file), "--output-dir", str(tmp_path / "out")]
            + list(extra),
            obj={},
        )
    printed = "\n".join(call.args[0] for call in errors.call_args_list)
    return result, manager, printed


def initialized_test_names(manager) -> list:
    """Return the test names the run handed to ``initialize_experiments``.

    Args:
        manager: The mock that stood in for ``ExperimentManager``.

    Returns:
        The names of the tests in the experiment configuration it received.
    """
    experiment_manager = manager.return_value.__enter__.return_value
    (experiment_config,) = experiment_manager.initialize_experiments.call_args.args
    return [test.name for test in experiment_config.tests]


def test_without_the_option_every_test_runs(config_file, tmp_path):
    """With no ``--test``, the experiment gets both tests."""
    result, manager, printed = invoke_run(config_file, tmp_path)

    assert result.exit_code == 0, printed
    assert initialized_test_names(manager) == list(TEST_NAMES)


def test_the_option_keeps_only_the_named_test(config_file, tmp_path):
    """``--test`` narrows the experiment to the one test it names."""
    result, manager, printed = invoke_run(
        config_file, tmp_path, "--test", "second handshake"
    )

    assert result.exit_code == 0, printed
    assert initialized_test_names(manager) == ["second handshake"]


def test_an_unknown_name_aborts_and_lists_the_tests(config_file, tmp_path):
    """An unknown name aborts the run before any experiment manager is made."""
    result, manager, printed = invoke_run(
        config_file, tmp_path, "--test", "no such test"
    )

    assert result.exit_code != 0
    assert "No test named 'no such test'" in printed
    for name in TEST_NAMES:
        assert f"'{name}'" in printed
    manager.assert_not_called()

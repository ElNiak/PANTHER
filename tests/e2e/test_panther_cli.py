import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.requires_docker

env = os.environ.copy()
env["COVERAGE_PROCESS_START"] = ".coveragerc"


@pytest.fixture(autouse=True)
def panther_has_a_home_of_its_own(tmp_path, monkeypatch):
    """Keep the runs out of ~/.panther, where a build deletes a file.

    The ``docker`` command still reads the developer's own settings, which name
    its context and can hold the Buildx plugin.
    """
    settings = os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))
    monkeypatch.setitem(env, "DOCKER_CONFIG", settings)
    monkeypatch.setitem(env, "HOME", str(tmp_path))


def test_cli_create_experiment_docker_compose_quic():
    result = subprocess.run(
        [
            "panther",
            "run",
            "--config",
            "tests/tests_ressources/quic_e2e_config_docker_compose.yaml",
            "--experiment-name",
            "test_experiment_quic_e2e_config_docker_compose",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0
    # Should test in the logs -> check with and without the flag
    # assert "All experiment tests completed." in result.stdout


def test_cli_create_experiment_shadow_ns_quic():
    result = subprocess.run(
        [
            "panther",
            "run",
            "--config",
            "tests/tests_ressources/quic_e2e_config_shadow_ns.yaml",
            "--experiment-name",
            "test_experiment_quic_e2e_config_shadow_ns",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0


def test_cli_create_experiment_shadow_ns_quic_invalid_impl():
    result = subprocess.run(
        [
            "panther",
            "run",
            "--config",
            "tests/tests_ressources/quic_e2e_config_shadow_ns_invalid_impl.yaml",
            "--experiment-name",
            "test_experiment_quic_e2e_config_shadow_ns_invalid_impl",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode != 0

    # assert "All experiment tests completed." in result.stdout


def test_cli_create_experiment_not_existing():
    result = subprocess.run(
        [
            "panther",
            "run",
            "--config",
            "tests/tests_ressources/e2e_config_not_existing.yaml",
            "--experiment-name",
            "test_experiment_not_existing",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode != 0
    # assert "Experiment created" in result.stdout


def test_cli_create_experiment_invalid():
    result = subprocess.run(
        [
            "panther",
            "run",
            "--config",
            "tests/tests_ressources/e2e_config_invalid.yaml",
            "--experiment-name",
            "test_experiment_invalid",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode != 0
    # assert "Experiment created" in result.stdout


def test_cli_invalid_command():
    result = subprocess.run(
        ["panther", "invalid-command"], capture_output=True, text=True, env=env
    )
    assert result.returncode != 0
    # assert "unrecognized arguments" in result.stderr

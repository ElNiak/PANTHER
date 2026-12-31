"""``panther config`` tells how often a test is replayed.

``config validate`` names the number of runs when a test has more than one, and
with ``--show-schema`` the runs of each replayed test. The samples that ``config
generate`` writes run each test once.
"""

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli


@pytest.fixture(autouse=True)
def no_docker(tmp_path, monkeypatch):
    """Point HOME and Docker away from this machine."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def validate(tmp_path):
    """Return a function that validates a file whose tests have these iterations."""

    def run(*iterations, flags=()):
        services = {
            role: {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": role, **target},
            }
            for role, target in (("server", {}), ("client", {"target": "server"}))
        }
        tests = [
            {
                "name": f"Test {letter}",
                "network_environment": {"type": "docker_compose"},
                "services": services,
                **({} if count is None else {"iterations": count}),
            }
            for letter, count in zip("abc", iterations)
        ]
        path = tmp_path / "experiment.yaml"
        path.write_text(yaml.safe_dump({"tests": tests}))
        command = ["config", "validate", "--config", str(path), *flags]
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 0, result.output
        return [line.strip() for line in result.output.splitlines()]

    return run


def test_validate_names_the_number_of_runs(validate):
    lines = validate(None, 10)

    assert "✅ Found 2 test(s) in configuration, 11 runs with replays" in lines


def test_validate_says_nothing_of_replays_when_there_are_none(validate):
    lines = validate(None, 1, flags=["--show-schema"])

    assert "✅ Found 2 test(s) in configuration" in lines
    assert "Test 1: Test a" in lines
    assert "Test 2: Test b" in lines
    assert not any("replays" in line or " runs" in line for line in lines)


def test_the_configuration_summary_names_the_runs_of_a_replayed_test(validate):
    lines = validate(None, 10, flags=["--show-schema"])

    assert "Test 1: Test a" in lines
    assert "Test 2: Test b (10 runs)" in lines


@pytest.mark.parametrize(
    "template", ["minimal", "basic", "advanced", "performance", "security"]
)
def test_a_generated_sample_runs_its_test_once(tmp_path, template):
    sample = tmp_path / "sample.yaml"
    command = ["config", "generate", "--template", template, "-o", str(sample)]
    assert CliRunner().invoke(cli, command).exit_code == 0

    [test] = yaml.safe_load(sample.read_text())["tests"]
    assert test.get("iterations", 1) == 1

    command = ["config", "validate", "--config", str(sample)]
    result = CliRunner().invoke(cli, command)
    assert result.exit_code == 0, result.output

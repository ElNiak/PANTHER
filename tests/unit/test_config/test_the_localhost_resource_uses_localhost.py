"""The Localhost test resource loads, and both of its tests use Localhost.

It needs no Docker daemon: ConfigurationManager still opens a Docker client,
and a missing daemon is only logged.
"""

from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager

LOCALHOST_RESOURCE = (
    Path(__file__).resolve().parents[2]
    / "tests_ressources"
    / "quic_e2e_config_localhost.yaml"
)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def test_both_tests_pair_picoquic_with_the_ivy_tester_under_localhost():
    _, experiment = ConfigurationManager().load_full_config(str(LOCALHOST_RESOURCE))

    environments = [test.network_environment.type for test in experiment.tests]
    assert environments == ["localhost_single_container"] * 2
    pairs = [
        {
            name: (service.implementation.name, service.protocol.role)
            for name, service in test.services.items()
        }
        for test in experiment.tests
    ]
    assert pairs == [
        {
            "picoquic_server": ("picoquic", "server"),
            "ivy_client": ("panther_ivy", "client"),
        },
        {
            "picoquic_client": ("picoquic", "client"),
            "ivy_server": ("panther_ivy", "server"),
        },
    ]
    first, second = experiment.tests
    assert first.services["ivy_client"].test == "quic_server_test_stream"
    assert second.services["ivy_server"].test == "quic_client_test_max"


def test_neither_test_keeps_a_setting_of_another_network_environment():
    tests = yaml.safe_load(LOCALHOST_RESOURCE.read_text())["tests"]

    assert [set(test["network_environment"]) for test in tests] == [{"type"}] * 2

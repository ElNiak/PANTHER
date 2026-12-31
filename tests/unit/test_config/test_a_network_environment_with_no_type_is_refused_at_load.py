"""A test's network_environment that names no type is refused at load.

A mapping with no ``type``, empty or with other settings only, is refused with
an error that names the setting, as a ``network_environment`` key with no value
is. ``load_full_config``, which ``panther run`` uses, the validating loader,
which ``panther config validate`` uses, and the web app's check all refuse it.
A test that leaves the key out still runs under Docker Compose.
"""

import copy

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.webapp.services.config_service import ConfigService

SERVICES = {
    "srv": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    },
    "cli": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {
            "name": "quic",
            "version": "rfc9000",
            "role": "client",
            "target": "srv",
        },
    },
}
LEFT_OUT = object()
NO_TYPE = pytest.mark.parametrize(
    "network",
    [{}, {"subnet": "10.0.0.0/8"}, {"typ": "shadow_ns"}],
    ids=["empty", "other-setting", "misspelt-type"],
)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _experiment(network):
    """Return a one-test experiment with this network_environment, or without one."""
    test = {"name": "t", "services": copy.deepcopy(SERVICES)}
    if network is not LEFT_OUT:
        test["network_environment"] = network
    return {"tests": [test]}


def _run(tmp_path, network):
    """Load the experiment as ``panther run`` does."""
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(_experiment(network)), encoding="utf-8")
    return ConfigurationManager().load_full_config(str(path))[1]


def _validate(tmp_path, network):
    """Load the experiment as ``panther config validate`` does."""
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(_experiment(network)), encoding="utf-8")
    manager = ConfigurationManager(experiment_file=str(path))
    return manager.load_and_validate_experiment_config()


LOADERS = pytest.mark.parametrize("load", [_run, _validate])


@LOADERS
@NO_TYPE
def test_a_network_environment_with_no_type_is_refused(tmp_path, load, network):
    with pytest.raises(ValueError) as caught:
        load(tmp_path, network)

    message = str(caught.value)
    assert "network_environment.type" in message
    assert "Field required" in message
    assert f"input_value={network!r}" in message


@NO_TYPE
def test_the_web_apps_check_refuses_it_at_the_same_setting(network):
    findings = ConfigService().validate_config_detailed(_experiment(network))

    assert [f.path for f in findings if f.severity == "error"] == [
        "tests.0.network_environment.type"
    ]


@LOADERS
def test_a_key_with_no_value_is_still_refused(tmp_path, load):
    with pytest.raises(ValueError, match="network_environment"):
        load(tmp_path, None)


@LOADERS
def test_a_test_that_leaves_the_key_out_runs_under_docker_compose(tmp_path, load):
    experiment = load(tmp_path, LEFT_OUT)

    assert experiment.tests[0].network_environment.type == "docker_compose"


@LOADERS
def test_a_named_type_is_built_as_written(tmp_path, load):
    experiment = load(tmp_path, {"type": "shadow_ns"})

    assert experiment.tests[0].network_environment.type == "shadow_ns"

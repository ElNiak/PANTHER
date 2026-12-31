"""A service cannot take a name the run keeps for its own events.

Each name is kept as a guard. "experiment" is the test case's id for the
run's own command-generation and Docker-build events, which a service's
command and build events, sent under its name, would share. "tester_analysis"
is the output analyzer's id for its events, which a service's own
tester-analysis events would share once they carry the service's name. An
experiment config, loaded from a file or built from a dict, refuses a service
whose key or ``name:`` field is one of the two; a ``name:`` that is not a
string is never one of them.
"""

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.models.experiment import ExperimentConfig


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _service(**extra):
    service = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "role": "server"},
    }
    service.update(extra)
    return service


def _experiment(services):
    """Return a one-test experiment config's data with these services."""
    return {
        "tests": [
            {
                "name": "handshake",
                "network_environment": {"type": "docker_compose"},
                "services": services,
            }
        ]
    }


def _load(tmp_path, services):
    """Load a one-test experiment config with these services, as a run does."""
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(_experiment(services)))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    return experiment


def _refusal(key, reserved):
    return (
        f"Service '{key}' is named '{reserved}', a name PANTHER keeps for its "
        "own run events: rename it"
    )


@pytest.mark.parametrize(
    ("services", "key", "reserved"),
    [
        ({"experiment": _service()}, "experiment", "experiment"),
        ({"client": _service(name="experiment")}, "client", "experiment"),
        ({"tester_analysis": _service()}, "tester_analysis", "tester_analysis"),
        ({"client": _service(name="tester_analysis")}, "client", "tester_analysis"),
        ({"experiment": _service(name="server")}, "experiment", "experiment"),
    ],
)
def test_a_service_named_after_a_run_marker_is_refused(
    tmp_path, services, key, reserved
):
    """A reserved name is refused by the service's key and by its name: field.

    A reserved key is refused even when the service's name: is another name.
    """
    with pytest.raises(ValueError) as refused:
        _load(tmp_path, services)

    assert _refusal(key, reserved) in str(refused.value)


def test_a_config_built_from_a_dict_refuses_a_reserved_key():
    """A config built from a dict, with no name: copied from the key, is refused."""
    with pytest.raises(ValueError) as refused:
        ExperimentConfig(**_experiment({"tester_analysis": _service()}))

    assert _refusal("tester_analysis", "tester_analysis") in str(refused.value)


@pytest.mark.parametrize("key", ["experiment_services", "server"])
def test_other_service_names_still_load(tmp_path, key):
    """A name that only contains a reserved one, or a plain name, loads."""
    experiment = _load(tmp_path, {key: _service()})

    [test] = experiment.tests
    assert list(test.services) == [key]


@pytest.mark.parametrize("name", [["server"], {"a": 1}])
def test_a_name_that_is_not_a_string_still_loads(tmp_path, name):
    """A name: that is a list or a mapping is no reserved name, so it loads."""
    experiment = _load(tmp_path, {"server": _service(name=name)})

    [test] = experiment.tests
    assert list(test.services) == ["server"]
    assert test.services["server"].name == name

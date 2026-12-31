"""A service missing its implementation or protocol, or its name, is refused at load.

The experiment builder refuses the whole test with a ValueError naming the
test, the service and each missing part, before any image is built, where it
once filled the part in with the name 'unknown'. A present implementation or
protocol with no name is refused the same way, and so are a protocol parameter
the protocol's schema refuses and a body the service's config class refuses,
beside any missing part; a warning, such as an unknown field, refuses nothing.
Both public loaders refuse:
``load_full_config``, which ``panther run`` uses, and the validating loader,
which ``panther config validate`` uses. Each config has two services, an IUT
server and a client that targets it. The plugin config resolver's registry is
process-global and any ConfigurationManager fills it, so no case relies on it
being empty.
"""

import copy
import re

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.components.builders import ExperimentBuilder

SERVER = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "role": "server"},
}

CLIENT = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "role": "client", "target": "srv"},
}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _server_without(*keys):
    """Return the IUT server's body without the given top-level keys."""
    return {key: value for key, value in SERVER.items() if key not in keys}


def _experiment(server):
    """Return a one-test experiment whose 'srv' service has a copy of the body."""
    return {
        "tests": [
            {
                "name": "t",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "srv": copy.deepcopy(server),
                    "cli": copy.deepcopy(CLIENT),
                },
            }
        ]
    }


def _config_file(tmp_path, server):
    """Write the experiment to a YAML file and return its path."""
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(_experiment(server)))
    return str(path)


def test_a_service_with_no_protocol_is_refused_at_build():
    with pytest.raises(ValueError) as caught:
        ExperimentBuilder().build(_experiment(_server_without("protocol")))

    message = str(caught.value)
    assert "Test 't': service 'srv': Missing protocol configuration" in message
    assert "implementation" not in message


def test_a_service_with_no_implementation_is_refused_at_build():
    with pytest.raises(ValueError) as caught:
        ExperimentBuilder().build(_experiment(_server_without("implementation")))

    message = str(caught.value)
    assert "Test 't': service 'srv': Missing implementation configuration" in message
    assert "protocol" not in message


def test_the_refusal_names_the_test_and_every_missing_part():
    with pytest.raises(ValueError) as caught:
        ExperimentBuilder().build(_experiment({}))

    assert str(caught.value) == (
        "Test 't': service 'srv': Missing implementation configuration; "
        "service 'srv': Missing protocol configuration"
    )


@pytest.mark.parametrize(
    "server",
    [_server_without("protocol"), {}],
    ids=["no-protocol", "empty-body"],
)
def test_load_full_config_refuses_a_service_with_no_protocol(tmp_path, server):
    path = _config_file(tmp_path, server)

    with pytest.raises(ValueError, match="service 'srv': Missing protocol"):
        ConfigurationManager().load_full_config(path)


def test_the_validating_loader_names_a_missing_implementation_by_its_service():
    config = _experiment(_server_without("implementation"))

    with pytest.raises(ValueError) as caught:
        ConfigurationManager().load_experiment_config(config, validate=True)

    message = str(caught.value)
    assert "service 'srv': Missing implementation configuration" in message
    assert "plugin 'unknown'" not in message


def test_auto_fix_off_still_refuses_a_missing_implementation():
    config = _experiment(_server_without("implementation"))

    with pytest.raises(ValueError) as caught:
        ExperimentBuilder().build(config, auto_fix=False)

    message = str(caught.value)
    assert message.startswith(
        "Test 't': service 'srv': Failed to build service configuration"
    )
    assert "Field required" in message


def test_a_refused_protocol_parameter_names_the_test_and_the_service():
    ConfigurationManager()
    server = {"protocol": {"name": "bgp", "role": "server", "hold_time": "soon"}}

    with pytest.raises(ValueError) as caught:
        ExperimentBuilder().build(_experiment(server))

    assert str(caught.value) == (
        "Test 't': service 'srv': Missing implementation configuration; "
        "service 'srv': Invalid parameter for protocol 'bgp': "
        "hold_time: 'soon' is not of type 'integer'"
    )


def test_a_service_level_warning_does_not_refuse_the_test():
    experiment = ExperimentBuilder().build(_experiment({**SERVER, "colour": "blue"}))

    assert experiment.tests[0].services["srv"].implementation.name == "picoquic"


def test_a_service_refusal_comes_before_the_tests_own_checks():
    config = _experiment(_server_without("protocol"))
    config["tests"][0]["iterations"] = "many"

    with pytest.raises(ValueError) as caught:
        ExperimentBuilder().build(config)

    assert (
        str(caught.value) == "Test 't': service 'srv': Missing protocol configuration"
    )


@pytest.mark.parametrize(
    ("server", "missing"),
    [
        (
            {**_server_without("implementation"), "implementation": {"type": "iut"}},
            "Implementation missing name",
        ),
        (
            {**_server_without("protocol"), "protocol": {"role": "server"}},
            "Protocol missing name",
        ),
    ],
    ids=["nameless-implementation", "nameless-protocol"],
)
@pytest.mark.parametrize("auto_fix", [True, False], ids=["auto-fix", "no-auto-fix"])
def test_a_part_with_no_name_is_refused(server, missing, auto_fix):
    with pytest.raises(ValueError, match=re.escape(f"service 'srv': {missing}")):
        ExperimentBuilder().build(_experiment(server), auto_fix=auto_fix)


def test_a_test_with_no_name_is_refused_without_a_key_error():
    config = _experiment(
        {**_server_without("protocol"), "protocol": {"role": "server"}}
    )
    del config["tests"][0]["name"]

    with pytest.raises(ValueError, match=re.escape("Test '?': service 'srv'")):
        ExperimentBuilder().build(config, auto_fix=False)


def test_a_complete_service_builds():
    experiment = ExperimentBuilder().build(_experiment(SERVER))

    services = experiment.tests[0].services
    assert services["srv"].implementation.name == "picoquic"
    assert services["srv"].protocol.name == "quic"

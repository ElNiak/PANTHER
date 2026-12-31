"""The experiment builder leaves the config dict it is given as it was.

The build fills in what a test or a service leaves out (a test's name, a
service's name, a protocol's role), drops an empty ``ports`` key, leaves out a
disabled execution environment and replaces each section with what it built.
It does all of that on copies: after the build the caller's dict, every test
and every service body and protocol in it, equals what it was, so building
twice from one dict gives the same experiment both times. The service builder,
called on its own, leaves the body it is given as it was too, and so does the
config editor's validation, which builds the experiment sections the same way.
"""

import copy
from types import MappingProxyType

import pytest

from panther.config.core.components.builders import ExperimentBuilder, ServiceBuilder
from panther.config.core.components.validators import validate_config_dict


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _experiment():
    """Return a one-test experiment that leaves out what the build fills in.

    The test has no name, no service has a name, the server's protocol has no
    role and its ``ports`` key is empty, the client's implementation carries a
    field its config class does not declare, and the test's one execution
    environment is disabled.
    """
    return {
        "tests": [
            {
                "network_environment": {"type": "docker_compose"},
                "execution_environment": [{"type": "strace", "enabled": False}],
                "services": {
                    "srv": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {"name": "quic", "version": "rfc9000"},
                        "ports": None,
                    },
                    "cli": {
                        "implementation": {
                            "name": "picoquic",
                            "type": "iut",
                            "not_declared": "kept",
                        },
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "client",
                            "target": "srv",
                        },
                    },
                },
            }
        ]
    }


@pytest.mark.parametrize("auto_fix", [True, False])
def test_the_build_leaves_the_whole_dict_as_it_was(auto_fix):
    config_dict = _experiment()
    if not auto_fix:
        # Without auto-fix the build fills in no test name or missing part
        config_dict["tests"][0]["name"] = "t"
        del config_dict["tests"][0]["services"]["srv"]["ports"]
    before = copy.deepcopy(config_dict)

    ExperimentBuilder().build(config_dict, auto_fix=auto_fix)

    assert config_dict == before


def test_the_build_leaves_a_protocol_under_the_implementation_as_it_was():
    # That protocol runs, and the build fills in the version it does not name
    config_dict = _experiment()
    nested = {"name": "quic", "role": "server"}
    server = config_dict["tests"][0]["services"]["srv"]
    server["implementation"]["protocol"] = nested
    before = copy.deepcopy(config_dict)

    experiment = ExperimentBuilder().build(config_dict)

    assert config_dict == before
    assert server["implementation"]["protocol"] is nested
    assert experiment.tests[0].services["srv"].protocol.role == "server"


@pytest.mark.parametrize("mapping", [dict, MappingProxyType])
def test_a_nameless_protocol_under_the_implementation_is_refused_and_left(mapping):
    # The build fills in a name to go on with, in a copy. The fixes before it
    # cannot copy a read-only mapping, so they are off
    config_dict = _experiment()
    nested = mapping({"role": "server", "version": "rfc9000"})
    server = config_dict["tests"][0]["services"]["srv"]
    server["implementation"]["protocol"] = nested

    with pytest.raises(ValueError, match="Protocol missing name"):
        ExperimentBuilder().build(config_dict, auto_fix=False)

    assert nested == {"role": "server", "version": "rfc9000"}


def test_building_twice_from_one_dict_gives_the_same_experiment():
    config_dict = _experiment()

    first = ExperimentBuilder().build(config_dict)
    second = ExperimentBuilder().build(config_dict)

    assert second.model_dump() == first.model_dump()
    assert first.tests[0].name == "unnamed_test"
    assert first.tests[0].services["srv"].protocol.role == "server"
    assert first.tests[0].execution_environment == []


BUILD_METHODS = pytest.mark.parametrize(
    "method", [ServiceBuilder.build, ServiceBuilder.build_with_port_registry]
)


@BUILD_METHODS
def test_the_service_builder_leaves_the_body_it_is_given_as_it_was(method):
    # The build writes the service's name, the protocol's role and the
    # implementation's undeclared field, and drops the empty ports key
    body = {
        "implementation": {"name": "picoquic", "type": "iut", "not_declared": "kept"},
        "protocol": {"name": "quic", "version": "rfc9000"},
        "ports": None,
    }
    protocol = body["protocol"]
    before = copy.deepcopy(body)

    first = method(ServiceBuilder(), body, service_name="srv")
    second = method(ServiceBuilder(), body, service_name="srv")

    assert body == before
    assert body["protocol"] is protocol
    assert second.model_dump() == first.model_dump()
    assert (first.name, first.protocol.role) == ("srv", "server")
    assert first.not_declared == "kept"


@BUILD_METHODS
def test_the_service_builder_leaves_a_body_with_a_nameless_protocol_as_it_was(method):
    # The build records the missing name as an error and goes on with a filled
    # in one, which it writes into the protocol
    body = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"version": "rfc9000"},
    }
    before = copy.deepcopy(body)
    builder = ServiceBuilder()

    method(builder, body, auto_fix=False, service_name="srv")

    assert "Protocol missing name" in builder.context.errors
    assert body == before


def test_one_body_built_under_two_names_keeps_each_name():
    body = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "role": "server"},
    }

    names = [ServiceBuilder().build(body, service_name=n).name for n in ("a", "b")]

    assert names == ["a", "b"]


def test_the_config_editors_validation_leaves_its_dict_as_it_was():
    # This guards the editor's path only: it fails when the builder writes into
    # a test or a service body, and passes on a check that deep-copies the
    # dict. The copy of a protocol is guarded by the build tests above alone,
    # as the raw model refuses a protocol with no name or role before anything
    # is built. It also refuses a test with no name and an empty ports key;
    # this dict is built, and the build still names each service
    data = _experiment()
    data["tests"][0]["name"] = "t"
    server = data["tests"][0]["services"]["srv"]
    server["protocol"]["role"] = "server"
    del server["ports"]
    before = copy.deepcopy(data)

    result = validate_config_dict(data)

    assert result.is_valid, [str(error) for error in result.errors]
    assert data == before

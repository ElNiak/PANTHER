"""Protocol parameters are checked against the registered protocol's config schema."""

import importlib

import pytest

from panther.config.core.components.builders import ExperimentBuilder
from panther.plugins.core.plugin_decorators import get_protocol_by_name


@pytest.fixture(autouse=True)
def protocols_registered():
    """Register the BGP and QUIC protocols, as plugin discovery does on a run."""
    for name in ("bgp", "quic"):
        importlib.import_module(
            f"panther.plugins.protocols.client_server.{name}.{name}"
        )
        assert get_protocol_by_name(name) is not None


def _experiment(protocol, implementation="frr"):
    """Return a one-test experiment whose server speaks the given protocol."""
    return {
        "tests": [
            {
                "name": "test1",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": implementation, "type": "iut"},
                        "protocol": {"role": "server", **protocol},
                    }
                },
            }
        ]
    }


def test_a_parameter_of_the_wrong_type_fails_the_build():
    config = _experiment({"name": "bgp", "hold_time": "soon"})

    with pytest.raises(ValueError, match="hold_time"):
        ExperimentBuilder().build(config)


@pytest.mark.parametrize("place", ["service", "implementation"])
@pytest.mark.parametrize(
    ("implementation", "names", "parameter", "value"),
    [
        ("picoquic", ("quic", "QUIC", "Quic"), "initial_max_data", "abc"),
        ("frr_bgp", ("bgp", "BGP", "Bgp"), "hold_time", "soon"),
        # No plugin of this name: it has no folder with the protocol's name
        ("frr", ("bgp", "BGP", "Bgp"), "hold_time", "soon"),
    ],
)
def test_a_wrong_parameter_is_refused_in_any_letter_case_of_the_protocol(
    implementation, names, parameter, value, place
):
    refusals = []
    for name in names:
        config = _experiment({"name": name, parameter: value}, implementation)
        if place == "implementation":
            [service] = config["tests"][0]["services"].values()
            service["implementation"]["protocol"] = service["protocol"]
        with pytest.raises(ValueError) as refused:
            ExperimentBuilder().build(config)
        refusals.append(str(refused.value))

    assert f"Invalid parameter for protocol {names[0]!r}: {parameter}" in refusals[0]
    assert set(refusals) == {refusals[0]}


def test_a_parameter_that_matches_its_schema_is_kept():
    config = _experiment({"name": "bgp", "hold_time": 90})

    experiment = ExperimentBuilder().build(config)

    protocol = experiment.tests[0].services["server"].protocol
    assert protocol.model_dump()["hold_time"] == 90


def test_a_parameter_the_schema_does_not_name_is_not_checked():
    config = _experiment({"name": "bgp", "local_preference": "high"})

    experiment = ExperimentBuilder().build(config)

    protocol = experiment.tests[0].services["server"].protocol
    assert protocol.model_dump()["local_preference"] == "high"


def test_a_protocol_with_no_registration_is_not_checked():
    config = _experiment({"name": "nosuch", "hold_time": "soon"})

    experiment = ExperimentBuilder().build(config)

    protocol = experiment.tests[0].services["server"].protocol
    assert protocol.model_dump()["hold_time"] == "soon"

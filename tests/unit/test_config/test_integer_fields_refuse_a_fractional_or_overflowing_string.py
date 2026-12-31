"""An integer config field reads a decimal string exactly, in ASCII digits only.

A decimal string whose value is a whole number loads as that number, as the
float does; one with a fractional part is refused, as the float is, rather than
truncated, and one too large for a float is refused with a ValueError, which
pydantic reports as a validation error, on every load path. A string holding an
underscore or a digit outside ASCII is refused; whitespace around the number,
of any script, is dropped first. A service's port mappings are written back
with plain integer port numbers.
"""

import pydantic
import pytest

from panther.config import ConfigurationManager
from panther.config.core.components.field_coercion import validate_integer_field
from panther.config.core.models.service import ServiceConfig, host_port_and_protocol


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.mark.parametrize(
    "value", ["0.5", "0.99", "1.9", "-0.5", "1.0e-999", ".5", "4443.5"]
)
def test_a_decimal_string_with_a_fractional_part_is_refused(value):
    with pytest.raises(ValueError) as caught:
        validate_integer_field(value, "f")

    assert str(caught.value) == (
        f"Cannot convert decimal string '{value}' with fractional part "
        "to integer for field 'f'"
    )


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(float("inf"), id="inf"),
        pytest.param(float("-inf"), id="minus-inf"),
        pytest.param(float("nan"), id="nan"),
    ],
)
def test_a_float_that_is_not_finite_is_refused_without_a_fractional_part(value):
    with pytest.raises(ValueError) as caught:
        validate_integer_field(value, "f")

    assert str(caught.value) == f"Cannot convert float {value} to integer for field 'f'"


@pytest.mark.parametrize(
    "value",
    [
        "1.5e400",
        "1.0e999",
        "-1.0e999",
        pytest.param("9" * 400 + ".0", id="four hundred nines"),
    ],
)
def test_a_decimal_string_too_large_for_a_float_is_refused(value):
    with pytest.raises(ValueError) as caught:
        validate_integer_field(value, "f")

    assert str(caught.value) == (
        f"Decimal string '{value}' is out of range for field 'f'"
    )


@pytest.mark.parametrize(
    "value",
    [
        "NaN.0",
        "Infinity.",
        pytest.param("1.0e9999999999999999999", id="an exponent decimal cannot hold"),
        "nan",
        "inf",
        "1e3",
        "4443/udp",
        "4_443",
        "1_0.5",
        "4443.0_0",
        "٤٤٤٣",
        "٤.0",
        "４４４３",
    ],
)
def test_a_string_that_is_not_an_ascii_number_is_refused(value):
    with pytest.raises(ValueError) as caught:
        validate_integer_field(value, "f")

    assert str(caught.value) == (
        f"Invalid integer value '{value}' for field 'f'. "
        "Expected integer or numeric string"
    )


@pytest.mark.parametrize(
    ("value", "read"),
    [
        ("4443", 4443),
        ("+4443", 4443),
        ("04443", 4443),
        (" 4443 ", 4443),
        pytest.param("\xa04443", 4443, id="after a no-break space"),
        ("4443.0", 4443),
        ("-4443.0", -4443),
        ("5.", 5),
        ("1.5e3", 1500),
        ("1.0e20", 10**20),
        ("9007199254740993.0", 9007199254740993),
    ],
)
def test_a_whole_number_string_loads_as_that_number(value, read):
    assert validate_integer_field(value, "f") == read


def test_a_host_side_too_large_for_a_float_is_refused_by_the_parser():
    with pytest.raises(ValueError, match="Decimal string '1.5e400' is out of range"):
        host_port_and_protocol("1.5e400:4443")


def server_ports(mappings):
    """Build a picoquic server publishing ``mappings``; return its ports."""
    return ServiceConfig(
        name="server",
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "version": "rfc9000", "role": "server"},
        ports=list(mappings),
    ).ports


@pytest.mark.parametrize(
    ("mapping", "written"),
    [
        ("4443.0:4443", "4443:4443"),
        ("4443:4443.0", "4443:4443"),
        ("04443:4444/udp", "4443:4444/udp"),
        ("+4443:+4443/tcp", "4443:4443/tcp"),
        ("1.5e3:4443", "1500:4443"),
        ("4443:4443/udp", "4443:4443/udp"),
        ("5443:4443", "5443:4443"),
    ],
)
def test_a_port_mapping_is_written_with_plain_port_numbers(mapping, written):
    assert server_ports([mapping]) == [written]


@pytest.mark.parametrize(
    ("mapping", "value"),
    [
        ("4_443:4444", "4_443"),
        ("4443:4_443", "4_443"),
        ("٤٤٤٣:4443", "٤٤٤٣"),
        ("4443.5:4443", "4443.5"),
        ("4443:1.0e999", "1.0e999"),
    ],
)
def test_a_port_the_coercion_refuses_is_refused_by_the_service_model(mapping, value):
    with pytest.raises(pydantic.ValidationError) as caught:
        server_ports([mapping])

    [error] = caught.value.errors()
    assert f"Invalid port numbers in {mapping}" in error["msg"]
    assert f"'{value}'" in error["msg"]


def server_pair(mapping):
    """Return a picoquic pair whose server publishes ``mapping``, as a dict."""
    return {
        "tests": [
            {
                "name": "integer fields",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                        "ports": [mapping],
                    },
                    "client": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "client",
                            "target": "server",
                        },
                    },
                },
            }
        ]
    }


@pytest.mark.parametrize("validate", [True, False])
def test_a_port_too_large_for_a_float_is_refused_by_name_at_load(validate):
    with pytest.raises(ValueError) as caught:
        ConfigurationManager().load_experiment_config(
            server_pair("1.5e400:4443"), validate=validate
        )

    assert "Invalid port numbers in 1.5e400:4443" in str(caught.value)
    assert "Decimal string '1.5e400' is out of range" in str(caught.value)


def test_a_loaded_pair_publishes_plain_port_numbers():
    experiment = ConfigurationManager().load_experiment_config(
        server_pair("04443.0:4443/udp"), validate=True
    )

    assert experiment.tests[0].services["server"].ports == ["4443:4443/udp"]

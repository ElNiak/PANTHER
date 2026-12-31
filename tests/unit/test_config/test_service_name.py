"""Tests for ServiceConfig.add_port_mapping.

A port is read as the ports list reads it, through ``validate_integer_field``:
numeric text and a whole float are added as plain integers, and anything else
that is not a whole number, a boolean included, is refused with a ValueError
that names the port, and leaves the mappings unchanged.
"""

import pytest

from panther.config.core.models.service import ServiceConfig


def _server():
    return ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "version": "rfc9000", "role": "server"},
    )


def test_add_port_mapping_valid():
    svc = ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "version": "rfc9000", "role": "server"},
    )
    svc.add_port_mapping(8080, 80)
    assert "8080:80" in svc.ports


def test_add_port_mapping_invalid():
    svc = ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "version": "rfc9000", "role": "server"},
    )
    with pytest.raises(ValueError, match="1-65535"):
        svc.add_port_mapping(0, 80)
    with pytest.raises(ValueError, match="1-65535"):
        svc.add_port_mapping(8080, 70000)


@pytest.mark.parametrize(
    "host_port, container_port, expected",
    [
        ("8080", "80", "8080:80"),
        (" 8080 ", 80, "8080:80"),
        ("4443.0", 4443, "4443:4443"),
        (4443.0, 4443.0, "4443:4443"),
    ],
)
def test_a_numeric_port_is_added_as_a_plain_integer(
    host_port, container_port, expected
):
    svc = _server()

    svc.add_port_mapping(host_port, container_port, "udp")

    assert svc.ports == [f"{expected}/udp"]


@pytest.mark.parametrize(
    "host_port, container_port, named",
    [
        ("http", 80, "host_port"),
        (8080, "eighty", "container_port"),
        ("", 80, "host_port"),
        (None, 80, "host_port"),
        (True, 80, "host_port"),
        (8080, True, "container_port"),
        (8080.5, 80, "host_port"),
    ],
)
def test_a_port_that_is_not_a_whole_number_is_refused_by_name(
    host_port, container_port, named
):
    svc = _server()

    with pytest.raises(ValueError, match=named):
        svc.add_port_mapping(host_port, container_port)

    assert svc.ports == []


def test_a_numeric_string_port_is_still_range_checked():
    svc = _server()

    with pytest.raises(ValueError, match="1-65535"):
        svc.add_port_mapping("70000", 80)

    assert svc.ports == []

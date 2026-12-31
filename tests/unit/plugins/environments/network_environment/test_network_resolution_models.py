import pytest
from pydantic import ValidationError

from panther.config.core.models.network_resolution import (
    NetworkAttribute,
    NetworkFormat,
    NetworkServiceInfo,
    PlaceholderInfo,
)


def test_network_service_info_secondary_endpoints_default_empty():
    info = NetworkServiceInfo(service_name="ivy_tester", ip_address="172.19.0.3")
    assert info.secondary_endpoints == {}


def test_network_service_info_secondary_endpoints_round_trip():
    info = NetworkServiceInfo(
        service_name="ivy_tester",
        ip_address="172.19.0.3",
        secondary_endpoints={"bgp_c": "10.0.0.2"},
    )
    payload = info.model_dump()
    rebuilt = NetworkServiceInfo.model_validate(payload)
    assert rebuilt.secondary_endpoints == {"bgp_c": "10.0.0.2"}


def test_network_service_info_refuses_an_ip_address_with_a_trailing_newline():
    with pytest.raises(ValidationError) as refusal:
        NetworkServiceInfo(service_name="ivy_tester", ip_address="10.0.0.1\n")
    (error,) = refusal.value.errors()
    assert error["loc"] == ("ip_address",)
    assert "Invalid IPv4 address format" in error["msg"]


def test_placeholder_info_secondary_name_default_none():
    info = PlaceholderInfo(
        service="ivy_tester",
        attribute=NetworkAttribute.IP,
        format_type=NetworkFormat.HEX,
        raw_placeholder="@{ivy_tester:ip:hex}",
    )
    assert info.secondary_name is None


def test_placeholder_info_secondary_name_round_trip():
    info = PlaceholderInfo(
        service="ivy_tester",
        attribute=NetworkAttribute.IP,
        format_type=NetworkFormat.HEX,
        secondary_name="bgp_c",
        raw_placeholder="@{ivy_tester:ip[bgp_c]:hex}",
    )
    rebuilt = PlaceholderInfo.model_validate(info.model_dump())
    assert rebuilt.secondary_name == "bgp_c"


def test_placeholder_info_refuses_a_service_with_a_trailing_newline():
    with pytest.raises(ValidationError) as refusal:
        PlaceholderInfo(
            service="ivy_tester\n",
            attribute=NetworkAttribute.IP,
            raw_placeholder="@{ivy_tester:ip}",
        )
    (error,) = refusal.value.errors()
    assert error["loc"] == ("service",)
    assert "Service name must start with letter" in error["msg"]

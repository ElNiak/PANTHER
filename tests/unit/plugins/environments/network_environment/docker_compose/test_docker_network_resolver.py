"""Tests for DockerComposeNetworkResolver.

A secondary endpoint resolves to its statically-assigned address on the
single-address auxiliary network; a primary IP resolves at runtime.
"""

import logging

import pytest

from panther.config.core.models.network_resolution import (
    NetworkAttribute,
    NetworkFormat,
    NetworkResolutionContext,
    NetworkServiceInfo,
    PlaceholderInfo,
)
from panther.core.exceptions import PlaceholderValidationException
from panther.plugins.environments.network_environment.docker_compose.docker_network_resolver import (
    DockerComposeNetworkResolver,
)


def _service_info_with_secondary(secondary_endpoints):
    return NetworkServiceInfo(
        service_name="ivy_tester",
        ip_address="172.19.0.3",
        secondary_endpoints=secondary_endpoints,
    )


def _placeholder_with_secondary(secondary_name, format_type):
    return PlaceholderInfo(
        service="ivy_tester",
        attribute=NetworkAttribute.IP,
        format_type=format_type,
        secondary_name=secondary_name,
        raw_placeholder=f"@{{ivy_tester:ip[{secondary_name}]:{format_type.value}}}",
    )


def test_generate_resolved_value_secondary_endpoint_hex():
    resolver = DockerComposeNetworkResolver()
    info = _service_info_with_secondary({"bgp_c": "10.0.0.2"})
    placeholder = _placeholder_with_secondary("bgp_c", NetworkFormat.HEX)
    assert resolver._generate_resolved_value(placeholder, info) == "0x0a000002"


def test_generate_resolved_value_secondary_endpoint_dotted():
    resolver = DockerComposeNetworkResolver()
    info = _service_info_with_secondary({"bgp_c": "10.0.0.2"})
    placeholder = _placeholder_with_secondary("bgp_c", NetworkFormat.DOTTED)
    assert resolver._generate_resolved_value(placeholder, info) == "10.0.0.2"


def test_generate_resolved_value_secondary_endpoint_decimal():
    resolver = DockerComposeNetworkResolver()
    info = _service_info_with_secondary({"bgp_c": "10.0.0.2"})
    placeholder = _placeholder_with_secondary("bgp_c", NetworkFormat.DECIMAL)
    assert resolver._generate_resolved_value(placeholder, info) == "167772162"


class _WarningRecords(logging.Handler):
    """Collect the WARNING records of one logger (PANTHER loggers do not propagate)."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _context_declaring_bgp_c():
    """Return a context whose ivy_tester declares one secondary endpoint, bgp_c."""
    context = NetworkResolutionContext(environment_type="docker_compose")
    context.add_service(_service_info_with_secondary({"bgp_c": "10.0.0.2"}))
    return context


def test_an_unknown_secondary_endpoint_resolves_to_the_unspecified_address_and_warns():
    """An undeclared secondary endpoint gives 0.0.0.0 and one WARNING, not an error.

    The sentinel is deliberate (commit a5ff75d0fb): the BGP version config
    rfc4271.yaml hands ``@{client_service:ip[bgp_c]:hex}`` to every BGP Ivy run
    for its speaker_c placeholders, and experiment configs that declare no
    bgp_c endpoint must still run.
    """
    resolver = DockerComposeNetworkResolver()
    handler = _WarningRecords()
    level = resolver.logger.level
    resolver.logger.setLevel(logging.WARNING)
    resolver.logger.addHandler(handler)
    try:
        results = resolver.resolve_network_placeholders(
            "x=@{ivy_tester:ip[bgp_d]:hex}", _context_declaring_bgp_c()
        )
    finally:
        resolver.logger.removeHandler(handler)
        resolver.logger.setLevel(level)

    assert [result.resolved_value for result in results] == ["0x00000000"]
    assert len(handler.messages) == 1
    assert "'bgp_d'" in handler.messages[0]
    assert "'ivy_tester'" in handler.messages[0]


def test_a_secondary_endpoint_on_a_non_ip_attribute_is_refused():
    resolver = DockerComposeNetworkResolver()
    raw = "@{ivy_tester:port[bgp_c]}"

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            f"run --port={raw}", _context_declaring_bgp_c()
        )

    assert (
        f"docker_compose takes a secondary endpoint only on ip, not port, for {raw}"
        in str(exc_info.value)
    )
    assert exc_info.value.context["resolution_context"]["placeholder"] == raw
    assert exc_info.value.context["resolution_context"]["expected_format"] == ""


def test_generate_resolved_value_primary_path_unchanged():
    """Without a secondary_name, an IP takes the primary path: resolve_hostname."""
    resolver = DockerComposeNetworkResolver()
    info = NetworkServiceInfo(service_name="ivy_tester", ip_address="172.19.0.3")
    placeholder = PlaceholderInfo(
        service="ivy_tester",
        attribute=NetworkAttribute.IP,
        format_type=NetworkFormat.HEX,
        raw_placeholder="@{ivy_tester:ip:hex}",
    )
    result = resolver._generate_resolved_value(placeholder, info)
    assert result == "$(resolve_hostname ivy_tester hex)"

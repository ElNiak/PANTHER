"""A service whose implementation or protocol is not a mapping is refused by name.

Such a value, text, a list, a number, a boolean or a bare key, reaches the
service's config class as written, and the refusal names the field, on
``load_full_config``, on the validating loader and from ``ServiceBuilder.build``
alike, instead of an AttributeError or TypeError from the service builder. Both
loaders' messages also name the test and the service, and keep the refusals of
the test's other services. A protocol written under the implementation does not
replace a malformed one. A mapping that is not a dict still has its plugin's
config class resolved and its protocol parameters checked.
"""

from collections import UserDict

import pytest

from panther.config import ConfigurationManager
from panther.config.core.components.builders import ServiceBuilder

HEAD = """tests:
  - name: "malformed service"
    network_environment:
      type: docker_compose
    services:
      server:
"""

IMPLEMENTATION = """        implementation:
          name: picoquic
          type: iut
"""

PROTOCOL = """        protocol:
          name: quic
          version: rfc9000
          role: server
"""

ROWS = (
    (
        "string implementation",
        HEAD + "        implementation: picoquic\n" + PROTOCOL,
        "implementation",
    ),
    (
        "bare implementation",
        HEAD + "        implementation:\n" + PROTOCOL,
        "implementation",
    ),
    (
        "list implementation",
        HEAD + "        implementation: [name, type]\n" + PROTOCOL,
        "implementation",
    ),
    (
        "number implementation",
        HEAD + "        implementation: 5\n" + PROTOCOL,
        "implementation",
    ),
    ("string protocol", HEAD + IMPLEMENTATION + "        protocol: quic\n", "protocol"),
    ("bare protocol", HEAD + IMPLEMENTATION + "        protocol:\n", "protocol"),
    (
        "list protocol",
        HEAD + IMPLEMENTATION + "        protocol: [name, role]\n",
        "protocol",
    ),
    (
        "boolean protocol",
        HEAD + IMPLEMENTATION + "        protocol: true\n",
        "protocol",
    ),
)


def load_full(path):
    """Load ``path`` the way ``panther run`` does."""
    return ConfigurationManager().load_full_config(str(path))


def load_validated(path):
    """Load ``path`` the way ``panther config validate`` does."""
    return ConfigurationManager(
        experiment_file=str(path)
    ).load_and_validate_experiment_config()


LOADERS = (("load_full_config", load_full), ("validating loader", load_validated))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def assert_server_refused(message, field):
    """Check that the message names the test, the server and the field."""
    assert message.startswith("Test 'malformed service': service 'server': ")
    assert "Failed to build service configuration" in message
    assert f"\n{field}\n" in message


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize(("label", "text", "field"), ROWS, ids=[row[0] for row in ROWS])
def test_a_malformed_implementation_or_protocol_is_refused_by_name(
    tmp_path, loader_name, loader, label, text, field
):
    config = tmp_path / "malformed.yaml"
    config.write_text(text)
    with pytest.raises(ValueError) as raised:
        loader(config)
    assert_server_refused(str(raised.value), field)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
def test_a_bare_protocol_does_not_hide_an_earlier_services_refusal(
    tmp_path, loader_name, loader
):
    config = tmp_path / "malformed.yaml"
    config.write_text(
        HEAD.replace("server:", "first:")
        + IMPLEMENTATION
        + "      second:\n"
        + IMPLEMENTATION
        + "        protocol:\n"
    )
    with pytest.raises(ValueError) as raised:
        loader(config)
    message = str(raised.value)
    assert (
        "service 'first': Missing protocol configuration; service 'second': " in message
    )
    assert "\nprotocol\n" in message


# The protocol block one level too deep, under the implementation
NESTED_PROTOCOL = """          protocol:
            name: quic
            version: rfc9000
            role: server
"""

CLIENT = (
    "      client:\n"
    + IMPLEMENTATION
    + PROTOCOL.replace("role: server", "role: client\n          target: server")
)

MALFORMED_PROTOCOLS = (
    ("bare", "", None),
    ("string", " quic", "quic"),
    ("list", " [name, role]", ["name", "role"]),
)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize(
    ("label", "text", "value"),
    MALFORMED_PROTOCOLS,
    ids=[row[0] for row in MALFORMED_PROTOCOLS],
)
def test_a_protocol_under_the_implementation_does_not_replace_a_malformed_one(
    tmp_path, loader_name, loader, label, text, value
):
    config = tmp_path / "malformed.yaml"
    # The client makes the test complete, so only the server's protocol is wrong
    config.write_text(
        HEAD + IMPLEMENTATION + NESTED_PROTOCOL + f"        protocol:{text}\n" + CLIENT
    )
    with pytest.raises(ValueError) as raised:
        loader(config)
    assert_server_refused(str(raised.value), "protocol")


SERVICE_BODIES = (
    ("string implementation", {"implementation": "picoquic"}, "implementation"),
    ("bare implementation", {"implementation": None}, "implementation"),
    ("list implementation", {"implementation": ["name", "type"]}, "implementation"),
    ("string protocol", {"protocol": "quic"}, "protocol"),
    ("bare protocol", {"protocol": None}, "protocol"),
    ("list protocol", {"protocol": ["name", "role"]}, "protocol"),
)


def service_body(**changed):
    """Return a complete service body with the given keys replaced."""
    return {
        "name": "server",
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        **changed,
    }


@pytest.mark.parametrize(
    ("label", "malformed", "field"),
    SERVICE_BODIES,
    ids=[row[0] for row in SERVICE_BODIES],
)
def test_the_service_builder_refuses_it_by_name_outside_a_test_too(
    label, malformed, field
):
    with pytest.raises(ValueError) as raised:
        ServiceBuilder().build(service_body(**malformed))
    message = str(raised.value)
    assert "Failed to build service configuration" in message
    assert f"\n{field}\n" in message


BUILD_METHODS = ("build", "build_with_port_registry")


def implementation_holding_a_protocol():
    """Return an implementation with a protocol of version draft29 under it."""
    return {
        "name": "picoquic",
        "type": "iut",
        "protocol": {"name": "quic", "version": "draft29", "role": "server"},
    }


@pytest.mark.parametrize("method", BUILD_METHODS)
@pytest.mark.parametrize(
    ("label", "text", "value"),
    MALFORMED_PROTOCOLS,
    ids=[row[0] for row in MALFORMED_PROTOCOLS],
)
def test_the_service_builder_keeps_a_malformed_protocol_for_its_refusal(
    method, label, text, value
):
    body = service_body(
        implementation=implementation_holding_a_protocol(), protocol=value
    )
    with pytest.raises(ValueError) as raised:
        getattr(ServiceBuilder(), method)(body)
    message = str(raised.value)
    assert "Failed to build service configuration" in message
    assert "\nprotocol\n" in message


@pytest.mark.parametrize("method", BUILD_METHODS)
@pytest.mark.parametrize("own_protocol", [False, True], ids=["none", "mapping"])
def test_a_protocol_under_the_implementation_is_still_copied_otherwise(
    method, own_protocol
):
    body = service_body(implementation=implementation_holding_a_protocol())
    if not own_protocol:
        del body["protocol"]

    # The auto-fix would add a protocol to the body that has none
    service = getattr(ServiceBuilder(), method)(body, auto_fix=False)

    assert service.protocol.version == "draft29"


@pytest.mark.parametrize("method", BUILD_METHODS)
def test_a_protocol_under_the_implementation_that_names_no_role_is_refused(method):
    # Filled in as for the service's own, the role would make this client a server
    implementation = implementation_holding_a_protocol()
    del implementation["protocol"]["role"]
    body = service_body(
        implementation=implementation,
        protocol={"name": "quic", "role": "client", "target": "srv"},
    )

    with pytest.raises(ValueError) as raised:
        getattr(ServiceBuilder(), method)(body)

    message = str(raised.value)
    assert "Failed to build service configuration" in message
    assert "\nprotocol.role\n  Field required" in message


@pytest.mark.parametrize("method", BUILD_METHODS)
def test_an_implementation_mapping_that_is_not_a_dict_gets_its_plugins_config(method):
    # The manager's constructor registers the plugins' config classes
    ConfigurationManager()
    body = service_body(implementation=UserDict(name="picoquic", type="iut"))

    service = getattr(ServiceBuilder(), method)(body)

    assert type(service).__name__ == "PicoquicConfig"


@pytest.mark.parametrize("method", BUILD_METHODS)
def test_a_protocol_mapping_that_is_not_a_dict_has_its_parameters_checked(method):
    # The manager's constructor registers the protocols' schemas
    ConfigurationManager()
    body = service_body(protocol=UserDict(name="bgp", role="server", hold_time="soon"))

    with pytest.raises(ValueError) as raised:
        getattr(ServiceBuilder(), method)(body)

    assert str(raised.value) == (
        "Invalid parameter for protocol 'bgp': "
        "hold_time: 'soon' is not of type 'integer'"
    )

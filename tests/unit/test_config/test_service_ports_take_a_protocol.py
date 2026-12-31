"""A service's port mapping may name its protocol, as Docker Compose's does.

``HOST:CONTAINER/udp`` and ``HOST:CONTAINER/tcp`` load with their suffix as
written and both port numbers written as plain integers; any other suffix is
refused, and both port numbers are still checked. A mapping holding whitespace
anywhere is refused.

The validating loader's two within-test conflict checks, the early one on the
raw config and the business rule, key a host port on its protocol: one host
port published as both ``/udp`` and ``/tcp`` loads, as Docker Compose allows,
and a mapping with no protocol publishes TCP. Both compare the parsed number,
so two spellings of one host port conflict, and both messages write the port
with the protocol it conflicts on, ``4443/tcp`` for a mapping that names none.
The early check keys a conflict only on a mapping the service model accepts: it
reads each mapping with the model's own reader, and leaves a mapping the model
refuses to the model, whose message names it, a port that overflows a float
included. The early check reads both sides, so on the validating loader each
side the reader reaches that is a whole decimal such as ``4443.0``, or that it
refuses as not a whole number, or as too long or too large to read, logs one
more coercion line than on
``load_full_config``. A side the reader never reaches logs nothing on either
loader: the container side after a host side refused as not a whole number, or
as too long or too large to read (``abc:4443.0``), and both sides of a mapping
refused first for its whitespace, shape or suffix (``4443.0:4443/sctp``); a
host side outside 1-65535 is refused only after both sides are read. The
business rules read the ports the model wrote, as plain integers, and log none.

Both checks read all of a test's mappings before they suggest a port, and share
one search for it, so a suggested alternative is no host port that a mapping of
the test publishes, wherever that mapping stands, and none already suggested for
the test. In the early check, a refused mapping keeps its port out only when its
host side, spaces around it aside, is plain ASCII digits. The alternative is one
of the 99 ports above the conflicting one, up to 65535, or else the nearest free
one below it, down to 1025, or else one from 50000 to 65535; when none of these
is free, the message says that no free port is near.

An empty ``ports:`` or ``tests:`` key reaches the model on the validating loader
as it does on ``load_full_config``. The Docker Compose port manager reads a host
port through ``host_port_and_protocol``.
"""

import logging
from types import SimpleNamespace

import pydantic
import pytest
import yaml
from click.testing import CliRunner

from panther.config import ConfigurationManager
from panther.config.core.models.service import ServiceConfig, host_port_and_protocol
from panther.core.exceptions.experiment_exceptions import ConfigurationError

PAIR = """tests:
  - name: "port protocols"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
        ports:
          - "{mapping}"
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server
"""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def load_server_ports(tmp_path, mapping):
    """Load a picoquic pair whose server publishes ``mapping``; return its ports."""
    config = tmp_path / "pair.yaml"
    config.write_text(PAIR.format(mapping=mapping))
    _, experiment = ConfigurationManager().load_full_config(str(config))
    return experiment.tests[0].services["server"].ports


def refusal(mapping):
    """Return the message ServiceConfig's validation gives for ``mapping``."""
    with pytest.raises(pydantic.ValidationError) as raised:
        ServiceConfig(
            name="server",
            implementation={"name": "picoquic", "type": "iut"},
            protocol={"name": "quic", "version": "rfc9000", "role": "server"},
            ports=[mapping],
        )
    [error] = raised.value.errors()
    return error["msg"]


def model_message(mapping):
    """Return the message a loader reports when the model refuses ``mapping``."""
    return refusal(mapping).removeprefix("Value error, ")


@pytest.mark.parametrize("mapping", ["4443:4443/udp", "4443:4443/tcp", "4443:4443"])
def test_a_mapping_with_or_without_a_protocol_loads_as_written(tmp_path, mapping):
    assert load_server_ports(tmp_path, mapping) == [mapping]


def test_a_udp_mapping_maps_different_host_and_container_ports(tmp_path):
    assert load_server_ports(tmp_path, "5443:4443/udp") == ["5443:4443/udp"]


def test_a_mapping_with_another_protocol_does_not_load(tmp_path):
    with pytest.raises(ValueError) as raised:
        load_server_ports(tmp_path, "4443:4443/sctp")

    assert "'sctp'" in str(raised.value)


@pytest.mark.parametrize(
    ("mapping", "protocol"),
    [
        ("4443:4443/sctp", "'sctp'"),
        ("4443:4443/UDP", "'UDP'"),
        ("4443:4443/", "''"),
        ("4443:4443/udp/tcp", "'udp/tcp'"),
    ],
)
def test_only_udp_or_tcp_may_follow_the_container_port(mapping, protocol):
    message = refusal(mapping)

    assert f"Invalid port protocol {protocol} in {mapping}" in message
    assert "only /udp or /tcp" in message


@pytest.mark.parametrize(
    ("mapping", "reason"),
    [
        ("4443:70000/udp", "Invalid container port: 70000"),
        ("4443:0/tcp", "Invalid container port: 0"),
        ("0:4443/udp", "Invalid host port: 0"),
        ("70000:4443/udp", "Invalid host port: 70000"),
    ],
)
def test_a_port_outside_1_to_65535_is_refused_with_a_protocol(mapping, reason):
    assert f"Invalid port numbers in {mapping}: {reason}" in refusal(mapping)


@pytest.mark.parametrize(
    ("mapping", "value"),
    [
        ("4443:/udp", "''"),
        ("4443:quic/udp", "'quic'"),
        ("4443/udp:4443", "'4443/udp'"),
    ],
)
def test_a_port_that_is_not_a_number_is_refused(mapping, value):
    message = refusal(mapping)

    assert f"Invalid port numbers in {mapping}" in message
    assert f"Invalid integer value {value}" in message


@pytest.mark.parametrize(
    "mapping",
    [
        "4443:4443 /udp",
        "4443:4443\n/udp",
        "4443:4443/udp ",
        "4443:4443 ",
        " 4443:4443",
        "4443 :4443",
        "4443:\t4443/tcp",
    ],
)
def test_a_mapping_holding_whitespace_is_refused(mapping):
    # Refused before any port is read, wherever the whitespace sits.
    assert f"Port mapping {mapping!r} holds whitespace" in refusal(mapping)


def server_pair(mappings, client_mappings=(), names=("port protocols",)):
    """Return a picoquic pair whose server publishes ``mappings``, as a dict.

    The client has a ``ports`` key only when ``client_mappings`` holds some. The
    experiment holds one test with this pair for each of ``names``.
    """
    return {
        "tests": [
            {
                "name": name,
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                        "ports": list(mappings),
                    },
                    "client": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "client",
                            "target": "server",
                        },
                        **({"ports": list(client_mappings)} if client_mappings else {}),
                    },
                },
            }
            for name in names
        ]
    }


def validate_server_ports(*pair):
    """Load ``server_pair(*pair)`` validated; return the first server's ports."""
    experiment = ConfigurationManager().load_experiment_config(
        server_pair(*pair), validate=True
    )
    return experiment.tests[0].services["server"].ports


def early_check_errors(tmp_path, *pair):
    """Return the errors the early check refuses ``server_pair(*pair)`` with."""
    with pytest.raises(ConfigurationError) as caught:
        validate_server_ports(*pair)
    assert caught.value.context["stage"] == "early_port"
    return caught.value.context["errors"]


def business_rule_errors(tmp_path, *pair):
    """Build ``server_pair(*pair)`` unchecked; return the business rules' errors."""
    config = tmp_path / "pair.yaml"
    # Unsorted, so the server's mappings are read before the client's
    config.write_text(yaml.safe_dump(server_pair(*pair), sort_keys=False))
    manager = ConfigurationManager()
    _, experiment = manager.load_full_config(str(config))
    result = manager.validate_experiment_config(experiment)
    return [str(error) for error in result.errors]


both_port_checks = pytest.mark.parametrize(
    "conflict_errors",
    [
        pytest.param(early_check_errors, id="early check"),
        pytest.param(business_rule_errors, id="business rule"),
    ],
)


@pytest.mark.parametrize(
    "mappings",
    [
        ["4443:4443/udp", "4443:4443/tcp"],
        ["4443:4443", "4443:4443/udp"],
    ],
)
def test_one_host_port_on_two_protocols_passes_validation(mappings):
    assert validate_server_ports(mappings) == mappings


@pytest.mark.parametrize(
    ("mappings", "protocol"),
    [
        (["4443:4443/udp", "4443:4443/udp"], "udp"),
        (["4443:4443", "4443:4443/tcp"], "tcp"),
        (["4443:4443", "04443:4444"], "tcp"),
    ],
)
def test_one_host_port_twice_on_one_protocol_is_refused_early(mappings, protocol):
    with pytest.raises(ConfigurationError) as caught:
        validate_server_ports(mappings)

    assert caught.value.context["stage"] == "early_port"
    assert f"Port 4443/{protocol} already used by service server" in str(caught.value)


def test_the_business_rule_keys_a_host_port_on_its_protocol(tmp_path):
    assert business_rule_errors(tmp_path, ["4443:4443/udp", "4443:4443/tcp"]) == []

    [error] = business_rule_errors(tmp_path, ["4443:4443/udp", "4443:4443/udp"])
    assert "Port 4443/udp already used by service server in the same test. " in error


def test_a_host_side_with_a_protocol_gets_the_named_message():
    with pytest.raises(ValueError) as caught:
        validate_server_ports(["4443/udp:4443"])

    assert "Invalid port numbers in 4443/udp:4443" in str(caught.value)


def test_a_decimal_host_side_passes_validation_as_a_plain_port_number():
    assert validate_server_ports(["4443.0:4443"]) == ["4443:4443"]


@pytest.mark.parametrize(
    "mappings",
    [
        ["4443:4443", "4443:4443/tcp"],
        ["4443:4443", "04443:4444"],
    ],
)
def test_the_business_rule_refuses_one_host_port_twice_on_one_protocol(
    tmp_path, mappings
):
    [error] = business_rule_errors(tmp_path, mappings)
    assert "Port 4443/tcp already used by service server in the same test. " in error


@pytest.mark.parametrize(
    ("mapping", "read"),
    [
        ("4443:4443", (4443, "tcp")),
        ("4443:4443/udp", (4443, "udp")),
        ("4443:4443/tcp", (4443, "tcp")),
        ("4443:4443/UDP", (4443, "tcp")),
        ("4443:4443/sctp", (4443, "tcp")),
        ("4443.0:4443", (4443, "tcp")),
        ("04443:4444", (4443, "tcp")),
    ],
)
def test_the_parser_reads_the_host_port_and_its_protocol(mapping, read):
    # Only "/udp" reads as UDP; the service model refuses any other suffix but
    # "/tcp" before the business rule or the port manager reads a mapping.
    assert host_port_and_protocol(mapping) == read


def test_the_parser_refuses_a_host_side_that_is_not_a_number():
    with pytest.raises(ValueError, match="Invalid integer value '4443/udp'"):
        host_port_and_protocol("4443/udp:4443")


@pytest.mark.parametrize(
    ("mappings", "message"),
    [
        (["4443:4443", " 4443:4443"], "Port mapping ' 4443:4443' holds whitespace"),
        ([" 4443:4443", "4443:4443"], "Port mapping ' 4443:4443' holds whitespace"),
        (["4443:4443", "4443 :4443"], "Port mapping '4443 :4443' holds whitespace"),
        (["4443:4443", "4443:4443 "], "Port mapping '4443:4443 ' holds whitespace"),
        (
            ["4443:4443:4443", "4443:4443:4443"],
            "Port mapping must be host:container format: 4443:4443:4443",
        ),
        (
            ["4443:4443", "4443:4443/sctp"],
            "Invalid port protocol 'sctp' in 4443:4443/sctp",
        ),
        (
            ["4443:4443", "4443:4443/UDP"],
            "Invalid port protocol 'UDP' in 4443:4443/UDP",
        ),
        (["4443:4443", "4443:abc"], "Invalid port numbers in 4443:abc"),
        (
            ["70000:4443", "70000:4443"],
            "Invalid port numbers in 70000:4443: Invalid host port: 70000",
        ),
    ],
)
def test_a_mapping_the_model_refuses_for_its_shape_gets_the_models_message(
    mappings, message
):
    with pytest.raises(ValueError) as caught:
        validate_server_ports(mappings)

    assert message in str(caught.value)
    assert "already used" not in str(caught.value)


class _Messages(logging.Handler):
    """Keep the message of every record a logger hands it."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture
def coercion_messages():
    """Return the messages the integer coercion logs while the test runs."""
    logger = logging.getLogger("panther.config.core.components.field_coercion")
    handler = _Messages()
    level, disabled = logger.level, logger.disabled
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    logger.addHandler(handler)
    yield handler.messages
    logger.removeHandler(handler)
    logger.setLevel(level)
    logger.disabled = disabled


@pytest.mark.parametrize("mapping", ["127.0.0.1:4443:4443", "[::1]:4443:4443"])
def test_a_mapping_with_three_sides_logs_no_unreadable_host_side(
    coercion_messages, mapping
):
    with pytest.raises(ValueError) as caught:
        validate_server_ports([mapping])

    assert f"Port mapping must be host:container format: {mapping}" in str(caught.value)
    assert not [m for m in coercion_messages if "Invalid integer value" in m]

    # A two-sided mapping whose host side is not a number is still read, and
    # its unreadable host side logged.
    with pytest.raises(ValueError):
        validate_server_ports(["4443/udp:4443"])
    assert [m for m in coercion_messages if "Invalid integer value '4443/udp'" in m]


def test_the_early_check_logs_one_more_unreadable_host_side_than_a_full_load(
    tmp_path, coercion_messages
):
    unreadable = "Invalid integer value '4443/udp'"
    with pytest.raises(ValueError):
        validate_server_ports(["4443/udp:4443"])
    validating = len([m for m in coercion_messages if unreadable in m])

    coercion_messages.clear()
    with pytest.raises(ValueError):
        business_rule_errors(tmp_path, ["4443/udp:4443"])
    full = len([m for m in coercion_messages if unreadable in m])

    # The early check reads the host side once, the builder once as it records
    # the hand-written host ports, then the model reads it.
    assert (validating, full) == (3, 2)


def coercion_lines(coercion_messages, line, load):
    """Run ``load``, letting a ValueError go; count the messages holding ``line``."""
    coercion_messages.clear()
    try:
        load()
    except ValueError:
        pass
    return len([m for m in coercion_messages if line in m])


@pytest.mark.parametrize(
    ("mapping", "line"),
    [
        ("4443:4443.0", "Converting decimal string '4443.0'"),
        ("4443:abc", "Invalid integer value 'abc'"),
        ("4443:4443.5", "Cannot convert decimal string '4443.5'"),
        ("4443:1.0e999", "Decimal string '1.0e999' is out of range"),
    ],
)
def test_the_early_check_logs_one_more_container_side_coercion_than_a_full_load(
    tmp_path, coercion_messages, mapping, line
):
    validating = coercion_lines(
        coercion_messages, line, lambda: validate_server_ports([mapping])
    )
    full = coercion_lines(
        coercion_messages, line, lambda: business_rule_errors(tmp_path, [mapping])
    )

    # The early check reads the container side once, the builder once as it
    # records the hand-written host ports, then the model reads it.
    assert (validating, full) == (3, 2)


def test_a_decimal_host_side_logs_its_coercion_once_more_than_a_full_load(
    tmp_path, coercion_messages
):
    line = "Converting decimal string '4443.0'"
    # Both loads must succeed: a mapping refused after its host side was
    # converted would log the same lines.
    assert validate_server_ports(["4443.0:4443"]) == ["4443:4443"]
    validating = len([m for m in coercion_messages if line in m])

    coercion_messages.clear()
    assert business_rule_errors(tmp_path, ["4443.0:4443"]) == []
    full = len([m for m in coercion_messages if line in m])

    # The early check reads the host side once, the builder once as it records
    # the hand-written host ports, then the model reads it; the
    # business rules read the plain port number the model wrote, and log none.
    assert (validating, full) == (3, 2)


@pytest.mark.parametrize(
    ("mapping", "protocol"),
    [
        ("4443:4443", "tcp"),
        ("4443:4443/udp", "udp"),
        ("4443:4443/tcp", "tcp"),
        ("4443.0:4443", "tcp"),
    ],
)
def test_the_early_check_refuses_a_mapping_the_model_accepts_twice(mapping, protocol):
    with pytest.raises(ConfigurationError) as caught:
        validate_server_ports([mapping, mapping])

    assert caught.value.context["stage"] == "early_port"
    assert f"Port 4443/{protocol} already used by service server" in str(caught.value)


@pytest.mark.parametrize(
    "mapping",
    [
        "4443/udp:4443",
        "4443:4443/sctp",
        "4443:4443/UDP",
        "4443:abc",
        "70000:4443",
        "4443",
        "4443:4443:4443",
        "127.0.0.1:4443:4443",
        "[::1]:4443:4443",
        " 4443:4443",
        "4443:4443\n/udp",
        pytest.param("9" * 5000 + ":4443", id="a host side int() cannot read"),
        pytest.param("4443:1.0e999", id="a container side that overflows"),
        pytest.param("1.0e999:4443", id="a host side that overflows"),
        pytest.param("٤٤٤٣:4443", id="a host side in other digits"),
        pytest.param("4_443:4443", id="a host side with an underscore"),
    ],
)
def test_the_early_check_leaves_a_mapping_the_model_refuses_to_the_model(mapping):
    message = model_message(mapping)

    with pytest.raises(ValueError) as caught:
        validate_server_ports([mapping, mapping])

    assert message in str(caught.value)
    assert "already used" not in str(caught.value)


def test_a_port_that_overflows_gets_a_message_naming_the_mapping(tmp_path):
    # Imported here, so the rest of the file still runs if the CLI cannot load.
    from panther.cli.core.main import cli

    named = "Invalid port numbers in 4443:1.0e999"
    with pytest.raises(ValueError, match=named):
        validate_server_ports(["4443:1.0e999"])
    # The early check runs on the non-validating loader too.
    with pytest.raises(ValueError, match=named):
        ConfigurationManager().load_experiment_config(
            server_pair(["4443:1.0e999"]), validate=False
        )

    config = tmp_path / "pair.yaml"
    config.write_text(PAIR.format(mapping="4443:1.0e999"))
    result = CliRunner().invoke(cli, ["config", "validate", "--config", str(config)])

    assert result.exit_code != 0
    assert "Configuration validation failed" in result.output
    assert named in result.output


@pytest.mark.parametrize(
    ("refused", "suggested"),
    [
        (" 4444:4444", 4445),
        ("4444:4444:1", 4445),
        ("4444", 4445),
        pytest.param(
            "0" * 5000 + "4444:4444:1", 4445, id="leading zeros int() cannot read"
        ),
        # A host side in other digits than ASCII ones is not counted.
        ("٤٤٤٤:4444:1", 4444),
    ],
)
def test_a_refused_mappings_host_port_is_not_suggested(refused, suggested):
    with pytest.raises(ConfigurationError) as caught:
        validate_server_ports(["4443:4443", refused, "4443:4443"])

    assert caught.value.context["stage"] == "early_port"
    assert f"Suggested alternative: {suggested}" in str(caught.value)


@pytest.mark.parametrize("refused", [" 4444:4444", "4444:4444:1", "4444"])
def test_a_port_refused_after_the_conflict_is_not_suggested(tmp_path, refused):
    [error] = early_check_errors(tmp_path, ["4443:4443", "4443:4443", refused])

    assert error.endswith("Suggested alternative: 4445")


def test_a_refused_port_below_the_conflict_is_not_suggested(tmp_path):
    [error] = early_check_errors(tmp_path, ["65535:4443", " 65534:4443", "65535:4443"])

    assert error.endswith("Suggested alternative: 65533")


def published(*ports):
    """Return one mapping for each host port in ``ports``."""
    return [f"{port}:4443" for port in ports]


@both_port_checks
@pytest.mark.parametrize(
    ("conflicting", "between", "suggested"),
    [
        pytest.param(65535, [], 65534, id="the highest port"),
        pytest.param(65534, [], 65535, id="the highest port is free"),
        pytest.param(65535, published(65534), 65533, id="the port below is used"),
        pytest.param(
            65500,
            published(*range(65501, 65536)),
            65499,
            id="every port above is used",
        ),
        pytest.param(
            4443,
            published(*range(4444, 4542)),
            4542,
            id="only the 99th port above is free",
        ),
        pytest.param(
            4443,
            published(*range(4444, 4543)),
            4442,
            id="the 99 ports above are used",
        ),
        pytest.param(
            1026,
            published(*range(1027, 1126)),
            1025,
            id="the lowest port tried is free",
        ),
        pytest.param(
            1026,
            published(1025, *range(1027, 1126)),
            50000,
            id="the lowest port tried is used",
        ),
        pytest.param(
            1024,
            published(*range(1025, 1124)),
            50000,
            id="no port below is tried",
        ),
        pytest.param(
            1024,
            published(*range(1025, 1124), *range(50000, 65534)),
            65534,
            id="the high range is used up to 65533",
        ),
        pytest.param(
            1024,
            published(*range(1025, 1124), *range(50000, 65535)),
            65535,
            id="the high range is used up to 65534",
        ),
    ],
)
def test_both_checks_suggest_the_first_free_port_they_try(
    tmp_path, conflict_errors, conflicting, between, suggested
):
    [mapping] = published(conflicting)
    [error] = conflict_errors(tmp_path, [mapping, *between, mapping])

    assert error.endswith(
        f"Port {conflicting}/tcp already used by service server in the same test. "
        f"Suggested alternative: {suggested}"
    )


@both_port_checks
@pytest.mark.parametrize(
    ("later", "client_mappings"),
    [
        pytest.param(["4444:4443"], [], id="same service"),
        pytest.param([], ["4444:4443"], id="other service"),
        pytest.param(["4444:4443/udp"], [], id="other protocol"),
    ],
)
def test_a_port_published_after_the_conflict_is_not_suggested(
    tmp_path, conflict_errors, later, client_mappings
):
    [error] = conflict_errors(
        tmp_path, ["4443:4443", "4443:4443", *later], client_mappings
    )

    assert error.endswith("Suggested alternative: 4445")


@both_port_checks
@pytest.mark.parametrize(
    ("mappings", "client_mappings", "repeating_service"),
    [
        pytest.param(["4443:4443"] * 3, [], "server", id="same service"),
        pytest.param(["4443:4443"], ["4443:4443"] * 2, "client", id="other service"),
    ],
)
def test_a_port_published_three_times_gets_two_suggestions(
    tmp_path, conflict_errors, mappings, client_mappings, repeating_service
):
    errors = conflict_errors(tmp_path, mappings, client_mappings)

    # Each error is on the service that repeats the port, and names the first
    # one that published it.
    sentence = "Port 4443/tcp already used by service server in the same test. "
    path = f"ERROR: tests.port protocols.services.{repeating_service}.ports"
    assert errors == [
        f"{path} - {sentence}Suggested alternative: 4444",
        f"{path} - {sentence}Suggested alternative: 4445",
    ]


@both_port_checks
def test_each_test_of_an_experiment_has_its_own_ports_and_suggestions(
    tmp_path, conflict_errors
):
    errors = conflict_errors(tmp_path, ["4443:4443"] * 2, [], ["first", "second"])

    assert errors == [
        f"ERROR: tests.{name}.services.server.ports - Port 4443/tcp already used by "
        "service server in the same test. Suggested alternative: 4444"
        for name in ["first", "second"]
    ]


@both_port_checks
def test_a_conflict_with_no_free_port_near_suggests_none(tmp_path, conflict_errors):
    # No port below 1025 is suggested, so a conflict on 1024 has only the 99
    # ports above it and the high range, and all of them are used.
    used = published(*range(1024, 1124), *range(50000, 65536))
    [error] = conflict_errors(tmp_path, [*used, "1024:4443"])

    assert error.endswith(
        "Port 1024/tcp already used by service server in the same test. "
        "No free port is near it"
    )


def write_server_without_ports(tmp_path):
    """Write the pair with an empty ``ports:`` key on the server; return its path."""
    config = tmp_path / "pair.yaml"
    config.write_text(PAIR.replace('          - "{mapping}"\n', ""))
    return str(config)


def test_an_empty_ports_key_loads_through_the_validating_loader(tmp_path):
    path = write_server_without_ports(tmp_path)
    _, full = ConfigurationManager().load_full_config(path)
    validated = ConfigurationManager().load_experiment_config(path, validate=True)
    loaded = ConfigurationManager(
        experiment_file=path
    ).load_and_validate_experiment_config()

    # The server gets its protocol's default port, as on load_full_config.
    assert full.tests[0].services["server"].ports == ["4443:4443/udp"]
    assert validated.tests[0].services["server"].ports == ["4443:4443/udp"]
    assert loaded.tests[0].services["server"].ports == ["4443:4443/udp"]


def test_an_empty_tests_key_gets_the_models_message(tmp_path):
    config = tmp_path / "empty.yaml"
    config.write_text("tests:\n")

    with pytest.raises(ValueError) as caught:
        ConfigurationManager(
            experiment_file=str(config)
        ).load_and_validate_experiment_config()

    assert "At least one test must be defined" in str(caught.value)


@pytest.mark.parametrize(
    ("mapping", "checked"),
    [("4443.0:4443", (4443, "tcp")), ("4443.0:4443/udp", (4443, "udp"))],
)
@pytest.mark.parametrize("check", ["check_port_availability", "verify_ports_released"])
def test_the_port_manager_reads_a_host_port_through_the_parser(
    monkeypatch, check, mapping, checked
):
    from panther.plugins.environments.network_environment.docker_compose import (
        docker_compose_port_manager,
    )

    manager = docker_compose_port_manager.DockerComposePortManager()
    seen = []
    read = []

    def available(port, max_retries=3, protocol="tcp", *, allow_time_wait=False):
        seen.append((port, protocol))
        return True

    def reading(port_mapping):
        read.append(port_mapping)
        return host_port_and_protocol(port_mapping)

    monkeypatch.setattr(
        manager, "_cleanup_stale_containers", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(manager, "_is_port_available", available)
    monkeypatch.setattr(docker_compose_port_manager, "host_port_and_protocol", reading)
    service = SimpleNamespace(
        service_name="server",
        service_config_to_test=SimpleNamespace(ports=[mapping]),
    )

    getattr(manager, check)([service])

    assert seen == [checked]
    assert read == [mapping]

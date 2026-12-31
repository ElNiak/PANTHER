"""Each value the integer coercion refuses is logged once, and a ports integer.

``validate_integer_field`` logs every refusal once at ERROR, with the message
of the error it raises: a boolean, a decimal string with a fractional part and
one out of range as well as text that is no number. The one exception is an
emptied port, which is left to the type check and logs nothing.

YAML reads some port mappings written without quotes, such as ``8080:22``, as
one integer. An integer among a service's ports is refused, on every load
path, with advice to write ``HOST:CONTAINER`` in quotes.
"""

import logging

import pydantic
import pytest
import yaml
from click.testing import CliRunner

from panther.config import ConfigurationManager
from panther.config.core.components.field_coercion import validate_integer_field
from panther.config.core.models.service import NetworkConfig, ServiceConfig

PAIR = """tests:
  - name: "unquoted port"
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
          - 8080:22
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


class _Records(logging.Handler):
    """Keep the level and message of every record a logger hands it."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append((record.levelno, record.getMessage()))


@pytest.fixture
def coercion_records():
    """Return the records the integer coercion logs while the test runs."""
    logger = logging.getLogger("panther.config.core.components.field_coercion")
    handler = _Records()
    level, disabled = logger.level, logger.disabled
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    logger.addHandler(handler)
    yield handler.records
    logger.removeHandler(handler)
    logger.setLevel(level)
    logger.disabled = disabled


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(True, id="true"),
        pytest.param(False, id="false"),
        pytest.param("64.7", id="fractional text"),
        pytest.param("1.0e999", id="text out of range"),
        pytest.param("64_7", id="text with an underscore"),
        pytest.param("abc", id="text that is no number"),
        pytest.param("", id="empty text"),
        pytest.param(64.7, id="fractional float"),
        pytest.param(float("inf"), id="infinite float"),
        pytest.param(None, id="none"),
        pytest.param([64], id="list"),
    ],
)
def test_each_refusal_logs_its_message_once_at_error(coercion_records, value):
    with pytest.raises(ValueError) as caught:
        validate_integer_field(value, "f")

    assert coercion_records == [(logging.ERROR, str(caught.value))]


@pytest.mark.parametrize("value", [64, "64", " 64 "])
def test_a_value_read_as_written_logs_nothing(coercion_records, value):
    assert validate_integer_field(value, "f") == 64

    assert coercion_records == []


def test_an_emptied_port_is_refused_without_an_error_line(coercion_records):
    with pytest.raises(pydantic.ValidationError) as caught:
        NetworkConfig(port=None)

    [error] = caught.value.errors()
    assert error["loc"] == ("port",)
    assert error["msg"] == "Input should be a valid integer"
    assert coercion_records == []


def test_a_port_that_is_no_number_still_logs_its_refusal(coercion_records):
    with pytest.raises(pydantic.ValidationError, match="Invalid integer value 'x'"):
        NetworkConfig(port="x")

    assert [level for level, _ in coercion_records] == [logging.ERROR]


def ports_refusal(ports):
    """Return the errors a server with ``ports`` is refused with."""
    with pytest.raises(pydantic.ValidationError) as caught:
        ServiceConfig(
            implementation={"name": "picoquic", "type": "iut"},
            protocol={"name": "quic", "version": "rfc9000", "role": "server"},
            ports=ports,
        )
    return [error["msg"] for error in caught.value.errors()]


@pytest.mark.parametrize(
    ("ports", "integer"),
    [
        pytest.param([yaml.safe_load("8080:22")], 484822, id="unquoted mapping"),
        pytest.param([4443], 4443, id="one port"),
        pytest.param(["4443:4443", 0], 0, id="after a mapping"),
        pytest.param({8080}, 8080, id="set"),
    ],
)
def test_an_integer_in_ports_is_refused_with_advice_to_quote(ports, integer):
    [message] = ports_refusal(ports)

    assert f"ports entry {integer} is an integer, not a HOST:CONTAINER" in message
    assert "write HOST:CONTAINER in quotes, as in '8080:22'" in message


def test_every_integer_in_ports_is_named_in_one_message():
    [message] = ports_refusal([484822, "4443:4443", 507802, None])

    assert "ports entries 484822, 507802 are integers, not HOST:CONTAINER" in message
    assert "write HOST:CONTAINER in quotes, as in '8080:22'" in message


@pytest.mark.parametrize(
    ("ports", "message"),
    [
        pytest.param([True], "Input should be a valid string", id="boolean"),
        pytest.param([44.5], "Input should be a valid string", id="float"),
        pytest.param([None], "Input should be a valid string", id="none"),
        pytest.param(8080, "Input should be a valid list", id="a lone integer"),
        pytest.param({8080: 22}, "Input should be a valid list", id="mapping"),
        pytest.param("8080:22", "Input should be a valid list", id="text"),
    ],
)
def test_any_other_wrong_type_in_ports_keeps_the_type_checks_message(ports, message):
    assert ports_refusal(ports) == [message]


@pytest.mark.parametrize("validate", [True, False])
def test_a_file_with_an_unquoted_mapping_is_refused_with_the_advice(tmp_path, validate):
    config = tmp_path / "pair.yaml"
    config.write_text(PAIR)

    with pytest.raises(ValueError) as caught:
        ConfigurationManager().load_experiment_config(str(config), validate=validate)

    assert "ports entry 484822 is an integer" in str(caught.value)
    assert "write HOST:CONTAINER in quotes" in str(caught.value)


def test_config_validate_shows_the_advice(tmp_path):
    # Imported here, so the rest of the file still runs if the CLI cannot load.
    from panther.cli.core.main import cli

    config = tmp_path / "pair.yaml"
    config.write_text(PAIR)

    result = CliRunner().invoke(cli, ["config", "validate", "--config", str(config)])

    assert result.exit_code != 0
    assert "ports entry 484822 is an integer" in result.output
    assert "write HOST:CONTAINER in quotes" in result.output

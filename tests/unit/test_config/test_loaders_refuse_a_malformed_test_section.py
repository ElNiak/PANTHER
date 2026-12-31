"""Both loaders refuse a malformed test section with the model's named error.

A test whose ``network_environment``, ``services`` block or service body is not
a mapping reaches TestConfig as written, and TestConfig refuses it with a
pydantic ValidationError whose location names the field, on
``load_full_config`` and on the validating loader alike. A bare
``network_environment:`` key is refused, not given the default a missing key
gets. A bare ``services:`` key holds no services, so it is refused as an empty
services block is. The early port check reads only mapping-shaped services
blocks and service bodies, leaves the rest to the model, and goes on to the
next body and the next test. A services block or network environment that is
a mapping but not a dict is built as a dict is.

A ``tests`` or ``ports`` value the model cannot read as a list, such as a
number, true, text or a mapping, reaches the model too, and both loaders'
messages name the field; but the auto-fix still turns an empty, zero or false
``tests`` value into an empty list, which is refused as holding no test. A
tuple, a deque, a set or an object with only ``__getitem__`` is read as a list
is.

An entry of ``tests`` that is no mapping, such as a number, text or a bare ``-``,
reaches the model as written, and both loaders' errors name its position. An
entry that only acts as a mapping is handed to the build; one that also has
``get``, iteration and item assignment is built as a dict is.
"""

from collections import deque
from collections.abc import Mapping

import pydantic
import pytest

from panther.config import ConfigurationManager
from panther.config.core.components.builders import ExperimentBuilder
from panther.core.exceptions.experiment_exceptions import ConfigurationError

SERVER = """
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
"""

CLIENT = """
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

NETWORK = """
    network_environment:
      type: docker_compose
"""

HEAD = """tests:
  - name: "malformed section"
"""

ROWS = (
    (
        "string network_environment",
        HEAD + "    network_environment: test_network\n    services:" + SERVER,
        ("network_environment",),
        "instance of NetworkEnvironmentConfig",
    ),
    (
        "bare network_environment",
        HEAD + "    network_environment:\n    services:" + SERVER,
        ("network_environment",),
        "instance of NetworkEnvironmentConfig",
    ),
    (
        "bare services",
        HEAD + NETWORK + "    services:\n",
        ("services",),
        "Services dictionary cannot be empty",
    ),
    (
        "list services",
        HEAD + NETWORK + "    services:\n      - server\n",
        ("services",),
        "Input should be a valid dictionary",
    ),
    (
        "bare service body",
        HEAD + NETWORK + "    services:" + CLIENT + "      server:\n",
        ("services", "server"),
        "instance of ServiceConfig",
    ),
    (
        "string service body",
        HEAD + NETWORK + "    services:" + CLIENT + "      server: foo\n",
        ("services", "server"),
        "instance of ServiceConfig",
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


def assert_refused(raised, loc, fragment):
    """Check that the refusal holds exactly one error, at ``loc``, naming it."""
    errors = raised.value.errors()
    assert [error["loc"] for error in errors] == [loc]
    assert fragment in errors[0]["msg"]


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize(
    ("label", "text", "loc", "fragment"), ROWS, ids=[row[0] for row in ROWS]
)
def test_a_malformed_test_section_is_refused_by_name(
    tmp_path, loader_name, loader, label, text, loc, fragment
):
    config = tmp_path / "malformed.yaml"
    config.write_text(text)
    with pytest.raises(pydantic.ValidationError) as raised:
        loader(config)
    assert_refused(raised, loc, fragment)


def test_a_bare_services_key_is_refused_with_auto_fix_off(tmp_path):
    config = tmp_path / "malformed.yaml"
    config.write_text(HEAD + NETWORK + "    services:\n")
    manager = ConfigurationManager(experiment_file=str(config), auto_fix_configs=False)
    with pytest.raises(pydantic.ValidationError) as raised:
        manager.load_and_validate_experiment_config()
    assert_refused(raised, ("services",), "Services dictionary cannot be empty")


TESTS_NOT_A_LIST = (
    ("a mapping", "tests:\n  t1:\n    name: a\n"),
    ("a number", "tests: 5\n"),
    ("true", "tests: true\n"),
    ("text", "tests: foo\n"),
    ("bytes", "tests: !!binary Zm9v\n"),
)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize(
    ("label", "text"), TESTS_NOT_A_LIST, ids=[row[0] for row in TESTS_NOT_A_LIST]
)
def test_a_tests_value_that_is_not_a_list_is_refused_by_name(
    tmp_path, loader_name, loader, label, text
):
    config = tmp_path / "malformed.yaml"
    config.write_text(text)
    with pytest.raises(ValueError) as raised:
        loader(config)
    assert "tests\n  Input should be a valid list" in str(raised.value)


GOOD_TEST = HEAD + NETWORK + "    services:" + SERVER + CLIENT

#: A value that is no mapping, as YAML text, given as an entry of ``tests``.
ENTRIES = (
    ("text", "foo"),
    ("a number", "5"),
    ("zero", "0"),
    ("null", ""),
    ("true", "true"),
    ("a list", "[name, t]"),
    ("a date", "2020-01-02"),
)


def refused_locations(error):
    """Return the locations of the pydantic refusal ``error`` was raised for."""
    while not isinstance(error, pydantic.ValidationError):
        assert error is not None, "no pydantic refusal in the chain"
        error = error.__cause__ or error.__context__
    return [refusal["loc"] for refusal in error.errors()]


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize(
    ("before", "position"),
    [("tests:\n", 0), (GOOD_TEST, 1)],
    ids=["first", "after a good test"],
)
@pytest.mark.parametrize(
    ("label", "entry"), ENTRIES, ids=[label for label, _ in ENTRIES]
)
def test_an_entry_that_is_no_mapping_is_refused_by_its_position(
    tmp_path, loader_name, loader, before, position, label, entry
):
    config = tmp_path / "malformed.yaml"
    config.write_text(f"{before}  - {entry}\n")
    with pytest.raises(ValueError) as raised:
        loader(config)
    assert refused_locations(raised.value) == [("tests", position)]
    assert (
        f"tests.{position}\n  Input should be a valid dictionary or instance of "
        "TestConfig"
    ) in str(raised.value)


@pytest.mark.parametrize("auto_fix", [True, False])
def test_an_entry_that_is_no_mapping_is_refused_with_validation_off(auto_fix):
    # The early port check runs on this loader too, before it reads validate
    with pytest.raises(ValueError) as raised:
        ConfigurationManager().load_experiment_config(
            {"tests": [None]}, validate=False, auto_fix=auto_fix
        )
    assert refused_locations(raised.value) == [("tests", 0)]


PORTS_NOT_A_LIST = (
    ("a number", "4443"),
    ("true", "true"),
    # The keys alone would be a conflict
    ("a mapping", '{"4443:4443": a, "04443:4443": b}'),
)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize(
    ("label", "value"), PORTS_NOT_A_LIST, ids=[row[0] for row in PORTS_NOT_A_LIST]
)
def test_a_ports_value_that_is_not_a_list_is_refused_by_name(
    tmp_path, loader_name, loader, label, value
):
    config = tmp_path / "malformed.yaml"
    config.write_text(
        HEAD + NETWORK + "    services:" + SERVER + f"        ports: {value}\n" + CLIENT
    )
    with pytest.raises(ValueError) as raised:
        loader(config)
    assert "Test 'malformed section': service 'server': " in str(raised.value)
    assert "ports\n  Input should be a valid list" in str(raised.value)


PORTS = '        ports:\n          - "4443:4443/udp"\n'
CONFLICT = SERVER + PORTS + CLIENT + PORTS

PAST_A_MALFORMED_SECTION = (
    (
        "a number before the test",
        HEAD.replace("tests:\n", "tests:\n  - 5\n")
        + NETWORK
        + "    services:"
        + CONFLICT,
        "tests.malformed section.services.client.ports",
    ),
    (
        "a list services block in an earlier test",
        HEAD
        + NETWORK
        + "    services:\n      - server\n"
        + '  - name: "later"\n'
        + NETWORK
        + "    services:"
        + CONFLICT,
        "tests.later.services.client.ports",
    ),
    (
        "a bare service body earlier in the same test",
        HEAD + NETWORK + "    services:\n      broken:" + CONFLICT,
        "tests.malformed section.services.client.ports",
    ),
    (
        "a ports number earlier in the same test",
        HEAD
        + NETWORK
        + "    services:"
        + SERVER.replace("server:", "broken:")
        + "        ports: 4443"
        + CONFLICT,
        "tests.malformed section.services.client.ports",
    ),
)


@pytest.mark.parametrize(
    ("label", "text", "path"),
    PAST_A_MALFORMED_SECTION,
    ids=[row[0] for row in PAST_A_MALFORMED_SECTION],
)
def test_the_early_port_check_reads_past_a_malformed_section(
    tmp_path, label, text, path
):
    config = tmp_path / "malformed.yaml"
    config.write_text(text)
    with pytest.raises(ConfigurationError) as raised:
        load_validated(config)
    assert raised.value.context["stage"] == "early_port"
    assert (
        f"{path} - Port 4443/udp already used by service server in the same test"
        in str(raised.value)
    )


class PlainMapping(Mapping):
    """A read-only mapping that is not a dict (and, unlike a mappingproxy, copies)."""

    def __init__(self, data):
        self.data = data

    def __getitem__(self, key):
        """Return the wrapped value at ``key``."""
        return self.data[key]

    def __iter__(self):
        """Iterate over the wrapped keys."""
        return iter(self.data)

    def __len__(self):
        """Return the number of wrapped keys."""
        return len(self.data)


def service_body(role):
    body = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": role},
    }
    if role == "client":
        body["protocol"]["target"] = "server"
    return body


def one_test_source(wrap, server_ports=None, client_ports=None):
    """Return a dict source of one test, its sections and bodies wrapped."""
    server = service_body("server")
    client = service_body("client")
    if server_ports is not None:
        server["ports"] = server_ports
    if client_ports is not None:
        client["ports"] = client_ports
    return {
        "tests": [
            {
                "name": "t",
                "network_environment": wrap({"type": "docker_compose"}),
                "services": wrap({"server": wrap(server), "client": wrap(client)}),
            }
        ]
    }


def load_one_test(wrap):
    """Load one test whose sections and bodies are passed through ``wrap``."""
    return ConfigurationManager().load_experiment_config(
        one_test_source(wrap), validate=False
    )


def test_a_mapping_that_is_not_a_dict_is_built_as_a_dict_is():
    from_dict = load_one_test(dict).tests[0]
    from_mapping = load_one_test(PlainMapping).tests[0]

    assert from_dict.services["server"].ports
    assert from_mapping.services["server"].ports == from_dict.services["server"].ports
    assert type(from_mapping.network_environment) is type(from_dict.network_environment)
    assert (
        from_mapping.network_environment.model_dump()
        == from_dict.network_environment.model_dump()
    )
    assert type(from_mapping.services["client"]) is type(from_dict.services["client"])


@pytest.mark.parametrize(
    "value",
    [None, 0, 5, {"t1": {}}, PlainMapping({"t1": {}}), bytearray(b"foo")],
    ids=["none", "zero", "number", "dict", "mapping that is no dict", "bytearray"],
)
def test_a_tests_value_that_is_not_a_list_is_refused_with_no_check_or_fix(value):
    # The early port check runs on this loader too, before it reads validate
    with pytest.raises(ValueError) as raised:
        ConfigurationManager().load_experiment_config(
            {"tests": value}, validate=False, auto_fix=False
        )
    assert "tests\n  Input should be a valid list" in str(raised.value)


def test_a_ports_mapping_that_is_not_a_dict_is_left_to_the_model():
    # Its keys alone would be a conflict
    ports = PlainMapping({"4443:4443": "a", "04443:4443": "b"})

    with pytest.raises(ValueError) as raised:
        ConfigurationManager().load_experiment_config(
            one_test_source(dict, server_ports=ports)
        )

    assert "ports\n  Input should be a valid list" in str(raised.value)


def test_the_early_port_check_reads_a_mapping_that_is_not_a_dict():
    source = one_test_source(
        PlainMapping, server_ports=["4443:4443/udp"], client_ports=["4443:4443/udp"]
    )

    with pytest.raises(ConfigurationError) as refused:
        ConfigurationManager().load_experiment_config(source)

    assert refused.value.context["stage"] == "early_port"
    assert (
        "tests.t.services.client.ports - Port 4443/udp already used by service server"
        in str(refused.value)
    )


class ActsAsMapping:
    """A dict's item access, on an object that is no Mapping."""

    def __init__(self, data):
        self.data = data
        self.keys, self.get = data.keys, data.get

    def __getitem__(self, key):
        """Return the wrapped value at ``key``."""
        return self.data[key]

    def __setitem__(self, key, value):
        """Set the wrapped value at ``key``."""
        self.data[key] = value

    def __iter__(self):
        """Iterate over the wrapped keys."""
        return iter(self.data)


def test_an_entry_that_only_acts_as_a_mapping_is_built_as_a_dict_is():
    source = one_test_source(dict)
    source["tests"] = [ActsAsMapping(source["tests"][0])]

    built = ConfigurationManager().load_experiment_config(source)

    assert built == ConfigurationManager().load_experiment_config(one_test_source(dict))
    assert built.tests[0].services["server"].ports


class GetItemOnly:
    """A sequence read through ``__getitem__`` alone: it has no ``__iter__``."""

    def __init__(self, items):
        self.items = items

    def __getitem__(self, index):
        """Return the wrapped item at ``index``."""
        return self.items[index]


@pytest.mark.parametrize("wrap", [tuple, deque, GetItemOnly])
def test_a_tests_value_read_as_a_list_is_built_as_a_list_is(wrap):
    source = one_test_source(dict)
    source["tests"] = wrap(source["tests"])

    built = ConfigurationManager().load_experiment_config(source, validate=False)

    server = built.tests[0].services["server"]
    from_list = load_one_test(dict).tests[0].services["server"]
    assert server.ports
    assert server.ports == from_list.ports
    assert type(server) is type(from_list)


def test_an_iterator_of_tests_is_built_as_a_list_is():
    source = {"tests": iter(one_test_source(dict)["tests"])}

    [built] = ExperimentBuilder().build(source, auto_fix=False).tests

    assert list(built.services) == ["server", "client"]


@pytest.mark.parametrize(
    ("wrap_tests", "wrap_ports"),
    [
        (tuple, list),
        (deque, list),
        (GetItemOnly, list),
        (list, tuple),
        (list, deque),
        (list, set),
        (list, GetItemOnly),
    ],
)
def test_the_early_port_check_reads_a_value_read_as_a_list(wrap_tests, wrap_ports):
    source = one_test_source(
        dict, server_ports=wrap_ports(["4443:4443/udp", "04443:4443/udp"])
    )
    source["tests"] = wrap_tests(source["tests"])

    with pytest.raises(ConfigurationError) as refused:
        ConfigurationManager().load_experiment_config(source)

    assert refused.value.context["stage"] == "early_port"

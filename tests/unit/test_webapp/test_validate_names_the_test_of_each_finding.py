"""Validate gives one finding per error, and each finding of a test names the test.

``ConfigService.validate_config_detailed`` backs the Config Builder's Validate
button. Each error of a config model is one finding, at its location in the
config and with the refused value, whichever step refused it: the raw model, a
plugin's config class or the logging section's check. A value the build moves
from a service's implementation to the service is reported where the config
gives it, under the implementation. A finding of one test names the test in its
message, and one of a service names the service. The business rules' errors come
before the build's, as the page shows the first ten findings only.
"""

import copy

import pytest
from pydantic import ValidationError

from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.models.experiment import ExperimentConfig
from panther.plugins.core import plugin_decorators
from panther.webapp.services.config_service import ConfigService

SERVER = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
}
CLIENT = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {
        "name": "quic",
        "version": "rfc9000",
        "role": "client",
        "target": "srv",
    },
}
WRONG_STRACE = {
    "type": "strace",
    "excluded_syscalls": 5,
    "trace_all_syscalls": "maybe",
    "trace_children": "maybe",
}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _test(name, **fields):
    """Return a two-service test with the given fields set."""
    return {
        "name": name,
        "network_environment": {"type": "docker_compose"},
        "services": {"srv": copy.deepcopy(SERVER), "cli": copy.deepcopy(CLIENT)},
        **fields,
    }


def _found(severity, *tests, **sections):
    """Return (path, message) of each finding of a severity, in order."""
    findings = ConfigService().validate_config_detailed(
        {"tests": list(tests), **sections}
    )
    return [(f.path, f.message) for f in findings if f.severity == severity]


def test_three_wrong_fields_of_a_plugin_give_three_errors():
    errors = _found(
        "error", _test("a"), _test("b", execution_environment=[WRONG_STRACE])
    )

    place = "tests.1.execution_environment.0"
    assert [path for path, _ in errors] == [
        f"{place}.excluded_syscalls",
        f"{place}.trace_all_syscalls",
        f"{place}.trace_children",
    ]
    assert all(message.startswith("Test 'b': Input should be") for _, message in errors)
    assert not any("https://" in message for _, message in errors)
    assert errors[0][1].endswith("[type=list_type, input_value=5, input_type=int]")
    assert "input_value='maybe'" in errors[1][1]


def test_one_typo_in_two_tests_gives_two_warnings_that_name_them():
    warnings = _found("warning", _test("a", stepz=1), _test("b", stepz=1))

    assert [message for _, message in warnings if "stepz" in message] == [
        "Test 'a': Unknown field 'stepz' in test configuration",
        "Test 'b': Unknown field 'stepz' in test configuration",
    ]


def test_the_environments_build_warnings_name_the_test():
    warnings = _found(
        "warning",
        _test(
            "a",
            network_environment={"type": "docker_compose", "no_such": 1},
            execution_environment=[
                {"type": "strace", "no_such": 1},
                {"type": "no_such_environment"},
            ],
        ),
        _test("b", network_environment={"type": "no_such_network"}),
    )

    built = [message for path, message in warnings if path == "config"]
    assert [message[: len("Test 'a': ")] for message in built] == [
        "Test 'a': ",
        "Test 'a': ",
        "Test 'a': ",
        "Test 'b': ",
    ]


def test_a_business_rules_finding_names_the_test():
    one_service = {"services": {"srv": copy.deepcopy(SERVER)}}

    errors = _found("error", _test("a", **one_service), _test("b", **one_service))

    assert [message.split(" (found")[0] for _, message in errors] == [
        "Test 'a': At least 2 services must be defined",
        "Test 'b': At least 2 services must be defined",
    ]


def test_a_business_rules_warning_names_the_test():
    warnings = _found("warning", _test("a"), _test("b"))

    assert [
        message.split(".")[0] for _, message in warnings if "No tester" in message
    ] == [
        "Test 'a': No tester service defined",
        "Test 'b': No tester service defined",
    ]


def test_each_refused_service_is_one_error_that_names_it():
    test = _test("t")
    for name in ("srv", "cli"):
        test["services"][name]["implementation"]["alpn"] = 5

    errors = _found("error", test)

    assert errors == [
        (
            f"tests.0.services.{name}.implementation.alpn",
            f"Test 't': service '{name}': Input should be a valid string "
            "[type=string_type, input_value=5, input_type=int]",
        )
        for name in ("srv", "cli")
    ]


@pytest.mark.parametrize(
    "own, nested, path",
    [
        ({"alpn": 5}, {}, "alpn"),
        ({"alpn": "h3"}, {"alpn": 5}, "implementation.alpn"),
        ({"alpn": 5}, {"alpn": 5}, "implementation.alpn"),
        (
            {},
            {"protocol": {"name": "quic", "role": "boss"}},
            "implementation.protocol.role",
        ),
        (
            {},
            {"protocol": {"name": "quic", "version": "rfc9000"}},
            "implementation.protocol.role",
        ),
        ({}, {"protocol": 5}, "implementation.protocol"),
        ({"version": {"client": 5}}, {}, "version.client"),
        (
            {},
            {"version_config": {"version": "rfc9000", "client": 5}},
            "implementation.version_config.client",
        ),
        (
            {"version": {"client": 5}},
            {"version_config": {"version": "rfc9000", "client": 6}},
            "version.client",
        ),
        (
            {"version": {"client": 5}},
            {"version_config": {"version": "rfc9000", "client": 5}},
            "version.client",
        ),
        (
            {"version": {"client": None}},
            {"version_config": {"version": "rfc9000", "client": 5}},
            "implementation.version_config.client",
        ),
    ],
    ids=[
        "the-services-own-field",
        "moved-over-a-good-one",
        "moved-over-an-equal-one",
        "nested-protocol",
        "nested-protocol-without-a-role",
        "nested-protocol-that-is-no-mapping",
        "the-services-own-version-block",
        "version-config",
        "version-block-over-a-version-config",
        "version-block-over-an-equal-version-config",
        "version-config-over-an-empty-setting",
    ],
)
def test_a_refused_value_is_reported_where_the_config_gives_it(own, nested, path):
    test = _test("t")
    test["services"]["srv"].update(own)
    test["services"]["srv"]["implementation"].update(nested)

    [(found, message)] = _found("error", test)

    assert found == f"tests.0.services.srv.{path}"
    assert message.startswith("Test 't': service 'srv': ")
    value = test["services"]["srv"]
    for part in path.split("."):
        # A missing key is refused with the mapping it is missing from
        value = value.get(part, value)
    assert f"input_value={value!r}, " in message


def test_an_empty_setting_beside_a_version_config_is_reported_where_it_stands(
    monkeypatch,
):
    # No protocol is registered, so no version file is picked: the two blocks
    # are not merged
    monkeypatch.setattr(plugin_decorators, "get_protocol_plugins", dict)
    test = _test("t")
    server = test["services"]["srv"]
    del server["protocol"]["version"]
    server["implementation"]["version_config"] = {"commit": "x"}
    server["version"] = {"commit": None}

    [(found, message)] = _found("error", test)

    assert found == "tests.0.services.srv.version.commit"
    assert message.startswith("Test 't': service 'srv': ")
    assert "input_value=None" in message


def test_a_refused_enabled_of_an_unregistered_environment_is_named():
    entries = [{"type": "no_such_environment", "enabled": "zz"}]

    [(path, message)] = _found("error", _test("t", execution_environment=entries))

    assert path == "tests.0.execution_environment.0.enabled"
    assert message.startswith("Test 't': Input should be a valid boolean")


def test_a_service_the_builder_refuses_itself_is_one_error_at_the_service():
    test = _test("t")
    test["services"]["srv"]["protocol"]["version"] = "no_such_version"

    [(path, message)] = _found("error", test)

    assert path == "tests.0.services.srv"
    assert message.startswith(
        "Test 't': service 'srv': protocol.version 'no_such_version'"
    )
    assert message.count("Test 't'") == 1


def test_every_error_of_a_long_list_is_kept():
    services = {
        f"s{number}": {**copy.deepcopy(SERVER), "ports": 5} for number in range(20)
    }

    errors = _found("error", _test("t", services=services))

    assert errors == [
        (
            f"tests.0.services.s{number}.ports",
            f"Test 't': service 's{number}': Input should be a valid list "
            "[type=list_type, input_value=5, input_type=int]",
        )
        for number in range(20)
    ]


def test_the_business_rules_errors_come_before_the_builds():
    errors = _found(
        "error",
        _test(
            "t",
            services={"srv": copy.deepcopy(SERVER)},
            execution_environment=[WRONG_STRACE],
        ),
    )

    assert "At least 2 services" in errors[0][1]
    assert len(errors) == 4


def test_a_test_with_no_name_is_named_by_its_place():
    test = _test("t")
    del test["name"]

    [(path, message)] = _found("error", test)

    assert path == "tests.0.name"
    assert message.startswith("Test '?': Field required [type=missing, ")


def test_a_long_refused_value_is_cut_in_the_middle():
    test = _test("t")
    del test["name"]

    [(_, message)] = _found("error", test)
    with pytest.raises(ValidationError) as caught:
        ExperimentConfig(tests=[test])

    assert "..." in message
    assert message.removeprefix("Test '?': ") in str(caught.value)


def test_a_test_that_is_no_mapping_is_an_error_at_its_place():
    [(path, message)] = _found("error", 5)

    assert path == "tests.0"
    assert message.startswith("Input should be a valid dictionary")


def test_an_error_of_the_whole_list_names_no_test():
    [(path, message)] = _found("error", _test("t"), _test("t"))

    assert path == "tests"
    assert "Test names must be unique" in message


@pytest.mark.parametrize("name", ["t", "it's"])
def test_an_error_that_names_its_test_is_not_prefixed_again(name):
    entries = [{"type": "gdb"}, {"type": "gdb"}]

    [(path, message)] = _found("error", _test(name, execution_environment=entries))

    assert path == "tests.0.execution_environment"
    assert message.count("Test ") == 1
    assert f"Test '{name}'" in message


def test_a_build_error_with_no_text_is_named_by_its_type(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise ValueError

    monkeypatch.setattr(ExperimentBuilder, "build", refuse)

    assert _found("error", _test("t")) == [("config", "ValueError")]


def test_an_error_with_no_location_stands_at_config():
    # A top-level key that is no text cannot be given to the model at all
    findings = ConfigService().validate_config_detailed({"tests": [_test("t")], 5: 1})

    assert [(f.path, f.message) for f in findings if f.severity == "error"] == [
        ("config", "keywords must be strings")
    ]


def test_each_wrong_logging_field_is_one_error():
    errors = _found("error", _test("t"), logging={"level": 5, "format": 7})

    assert [path for path, _ in errors] == ["logging.level", "logging.format"]

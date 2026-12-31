"""Validate refuses a service that no plugin serves, as panther config validate does.

``ConfigService.validate_config_detailed`` backs the Config Builder's Validate
button. A service with an empty ``ports:`` key loads, so it is no error. A
service that no plugin serves is one error, in the words that ``panther config
validate`` refuses it in, also when a plugin was added while the server runs. A
service's time limit under 10 seconds or over an hour is a note. The logging
section is checked beside whatever else is refused.
"""

import copy
import importlib
import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import panther
from panther.config.core.components import validators
from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.models.service import ServiceConfig
from panther.plugins.core.plugin_catalog import PluginCatalog
from panther.plugins.core.plugin_config_resolver import get_plugin_config_resolver
from panther.plugins.core.plugin_discovery import PluginDiscovery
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
PLACE = "tests.0.services.srv.implementation"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _config(server=None, client=None, **sections):
    """Return a one-test config, with fields of its two services replaced."""
    services = {
        "srv": {**copy.deepcopy(SERVER), **(server or {})},
        "cli": {**copy.deepcopy(CLIENT), **(client or {})},
    }
    test = {
        "name": "t",
        "network_environment": {"type": "docker_compose"},
        "services": services,
    }
    return {"tests": [test], **sections}


def _two_tests(second_server):
    """Return a two-test config, with fields of the second test's server replaced."""
    data = _config()
    [second] = _config(second_server)["tests"]
    data["tests"].append({**second, "name": "second"})
    return data


def _found(severity, data):
    """Return (path, message) of each finding of a severity, in order."""
    return [
        (finding.path, finding.message)
        for finding in ConfigService().validate_config_detailed(data)
        if finding.severity == severity
    ]


def _refused_by_config_validate(data):
    """Return what the check behind panther config validate says of the plugins."""
    built = ExperimentBuilder().build(copy.deepcopy(data))
    return PluginCatalog().validate_experiment_plugins(built)[1]


def test_an_empty_ports_key_is_no_error():
    data = _config({"ports": None}, {"ports": None})
    before = copy.deepcopy(data)

    assert _found("error", data) == []
    assert data == before


def test_an_empty_ports_key_of_the_second_test_is_no_error():
    data = _two_tests({"ports": None})

    assert _found("error", data) == []


def test_a_missing_plugin_of_the_second_test_is_an_error_at_that_test():
    data = _two_tests({"implementation": {"name": "nosuchplugin", "type": "iut"}})

    assert _found("error", data) == [
        (
            "tests.1.services.srv.implementation",
            "Test 'second': service 'srv': Required IUT implementation plugin "
            "'nosuchplugin' not found",
        )
    ]


def test_a_ports_value_that_is_no_list_stays_an_error():
    [(path, _)] = _found("error", _config({"ports": 4443}))

    assert path == "tests.0.services.srv.ports"


@pytest.mark.parametrize("name", ["PICOQUIC", "nosuchplugin"])
@pytest.mark.parametrize(
    ("written", "kind"), [("iut", "IUT implementation"), ("testers", "tester")]
)
def test_a_service_whose_plugin_does_not_exist_is_an_error(name, written, kind):
    data = _config({"implementation": {"name": name, "type": written, "alpn": 5}})

    [(path, message)] = _found("error", data)

    [refusal] = _refused_by_config_validate(data)
    assert refusal == f"Required {kind} plugin '{name}' not found"
    assert (path, message) == (PLACE, f"Test 't': service 'srv': {refusal}")


def test_each_service_that_names_the_missing_plugin_is_an_error():
    missing = {"implementation": {"name": "nosuchplugin", "type": "iut"}}

    errors = _found("error", _config(missing, missing))

    assert [path for path, _ in errors] == [
        f"tests.0.services.{name}.implementation" for name in ("srv", "cli")
    ]


@pytest.mark.parametrize(
    ("name", "written", "says"),
    [
        ("picoquic", "testers", "is an IUT plugin: set implementation.type to 'iut'"),
        ("docker_compose", "iut", "is not an IUT or tester plugin"),
        ("docker_compose", "IUT", "is not an IUT or tester plugin"),
        ("docker_compose", "testers", "is not an IUT or tester plugin"),
        ("gdb", "TESTERS", "is not an IUT or tester plugin"),
        ("gperf_cpu", "testers", "is not an IUT or tester plugin"),
        ("iterations", "iut", "is not an IUT or tester plugin"),
    ],
)
def test_a_service_whose_plugin_has_another_type_is_an_error(name, written, says):
    data = _config({"implementation": {"name": name, "type": written, "alpn": 5}})

    [(path, message)] = _found("error", data)

    [refusal] = _refused_by_config_validate(data)
    assert says in refusal
    assert path == PLACE
    assert message == refusal.replace("Service 't/srv'", "Test 't': service 'srv'")


def test_a_registered_plugins_wrong_field_stays_its_only_error():
    implementation = {**SERVER["implementation"], "alpn": 5}

    errors = _found("error", _config({"implementation": implementation}))

    assert [path for path, _ in errors] == [f"{PLACE}.alpn"]


def test_a_missing_plugin_is_told_beside_what_the_build_refuses():
    data = _config({"implementation": {"name": "nosuchplugin", "type": "iut"}})
    data["tests"][0]["execution_environment"] = [
        {"type": "strace", "excluded_syscalls": 5}
    ]

    assert [path for path, _ in _found("error", data)] == [
        PLACE,
        "tests.0.execution_environment.0.excluded_syscalls",
    ]


def test_a_failed_scan_is_logged_and_is_no_refusal_of_its_own(monkeypatch, caplog):
    def refused(self):
        raise PermissionError(13, "Permission denied", "first.py")

    data = _config({"implementation": {"name": "nosuchplugin", "type": "iut"}})
    assert len(_found("error", data)) == 1
    monkeypatch.setattr(PluginDiscovery, "discover_plugins", refused)
    # Its own records, whatever propagates
    logger = logging.getLogger(validators.__name__)
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)

    [(path, message)] = _found("error", data)

    assert path == PLACE
    assert message.endswith(
        "Required IUT implementation plugin 'nosuchplugin' not found"
    )
    [record] = [r for r in caplog.records if "scan for a service" in r.message]
    assert record.levelname == "WARNING"
    assert "Permission denied: 'first.py'" in record.message


# A child Python: the plugin it registers and imports stays in it. PANTHER is
# taken for an installed one, which reads the plugins under the user's home.
_ADDED_WHILE_RUNNING = '''
import importlib
from pathlib import Path
from unittest import mock

from panther.webapp.services.config_service import ConfigService

plugin_creator = importlib.import_module("panther.tools.plugins.plugin_creator")
mock.patch.object(plugin_creator, "is_development_mode", return_value=False).start()

quic = {"name": "quic", "version": "rfc9000"}
data = {"tests": [{
    "name": "t",
    "network_environment": {"type": "docker_compose"},
    "services": {
        "srv": {
            "implementation": {"name": "added_iut", "type": "iut", "speed": "fast"},
            "protocol": {**quic, "role": "server"},
        },
        "cli": {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {**quic, "role": "client", "target": "srv"},
        },
    },
}]}


def show(step):
    for finding in ConfigService().validate_config_detailed(data):
        if finding.severity == "error":
            print("RESULT", step, finding.path)


show("before")
folder = Path.home() / ".panther/plugins/services/iut/quic/added_iut"
folder.mkdir(parents=True)
(folder / "added_iut.py").write_text("raise NameError('a typo')")
show("broken")
(folder / "added_iut.py").write_text("""
from panther.config.core.models.service import ServiceConfig
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType


class AddedConfig(ServiceConfig):
    speed: int = 1


@register_plugin(PluginType.IUT, name="added_iut", supported_protocols=["quic"])
class AddedIUT:
    pass


AddedIUT._PLUGIN_MANIFEST.config_model = AddedConfig
""")
show("repaired")
'''


def test_a_plugin_added_and_repaired_while_the_server_runs_is_found(tmp_path):
    completed = subprocess.run(
        [sys.executable, "-c", _ADDED_WHILE_RUNNING],
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "PYTHONPATH": str(Path(panther.__file__).resolve().parents[1]),
        },
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr[-4000:]
    lines = [x for x in completed.stdout.splitlines() if x.startswith("RESULT ")]
    assert lines == [
        f"RESULT before {PLACE}",
        f"RESULT broken {PLACE}",
        f"RESULT repaired {PLACE}.speed",
    ]


def test_the_logging_section_is_checked_beside_a_missing_implementation():
    data = _config(logging={"level": 5})
    del data["tests"][0]["services"]["srv"]["implementation"]

    assert [path for path, _ in _found("error", data)] == [PLACE, "logging.level"]


@pytest.mark.parametrize("data", [["tests", "logging"], "tests and logging"])
def test_a_text_that_is_no_mapping_is_one_error(data):
    [(path, message)] = _found("error", data)

    assert path == "config"
    assert "must be a mapping" in message


@pytest.mark.parametrize(
    ("limit", "note"),
    [
        (9, "Very short timeout may cause issues"),
        (10, None),
        (3600, None),
        (3601, "Very long timeout may waste resources"),
    ],
)
def test_a_services_time_limit_out_of_range_is_a_note(limit, note):
    findings = ConfigService().validate_config_detailed(_config({"timeout": limit}))

    assert [
        (finding.severity, finding.path, finding.message)
        for finding in findings
        if "No tester" not in finding.message
    ] == (
        [("warning", "services.srv.timeout", f"Test 't': service 'srv': {note}")]
        if note
        else []
    )


def test_the_page_shows_a_time_limits_note_as_a_warning(monkeypatch):
    page = importlib.import_module("panther.webapp.pages.config_builder")
    toasts = MagicMock()
    monkeypatch.setattr(
        importlib.import_module(page.notify_error.__module__), "ui", toasts
    )
    editor = MagicMock()
    editor.validate.return_value = None
    editor.get_as_dict.return_value = _config({"timeout": 5})

    page._validate(ConfigService(), editor)

    shown = [
        (call.args[0], call.kwargs["type"]) for call in toasts.notify.call_args_list
    ]
    assert (
        "services.srv.timeout: Test 't': service 'srv': Very short timeout may "
        "cause issues",
        "warning",
    ) in shown
    assert not [text for text, kind in shown if kind == "negative"]


def test_the_business_rules_read_what_the_build_filled_in(monkeypatch):
    # A default of the plugin's class: the raw model has the 60 s of every service
    class HurriedConfig(ServiceConfig):
        timeout: int = 5

    monkeypatch.setattr(
        get_plugin_config_resolver(),
        "resolve_service_config_class",
        lambda *_: HurriedConfig,
    )

    noted = [path for path, _ in _found("warning", _config()) if "timeout" in path]

    assert noted == ["services.srv.timeout", "services.cli.timeout"]

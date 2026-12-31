"""The webapp's detailed validation applies each plugin's config class.

ConfigService.validate_config_detailed backs the config builder's Validate
button. It builds the experiment as ``panther run`` does, so a value a plugin's
config class refuses is an error. It keeps the model check that reports a
missing implementation, network environment, protocol or test name, and a
config the build refuses still gets the business rules and the logging check.
"""

import copy
import os
import subprocess
import sys
from pathlib import Path

import pytest

from panther.webapp.services.config_service import ConfigService

_REPO_ROOT = Path(__file__).resolve().parents[3]

_SERVER = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "role": "server"},
}
_CLIENT = {
    "implementation": {"name": "panther_ivy", "type": "testers"},
    "protocol": {"name": "quic", "role": "client", "target": "server"},
}


@pytest.fixture(autouse=True)
def _home_in_tmp_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))


def _config(**test_fields):
    test = {
        "name": "Test1",
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": copy.deepcopy(_SERVER),
            "client": copy.deepcopy(_CLIENT),
        },
    }
    test.update(test_fields)
    return {"tests": [test]}


def _paths(findings, severity):
    return [f.path for f in findings if f.severity == severity]


def _messages(findings, severity):
    return [f.message for f in findings if f.severity == severity]


def test_a_wrong_typed_strace_field_is_an_error():
    data = _config(execution_environment=[{"type": "strace", "excluded_syscalls": 5}])

    findings = ConfigService().validate_config_detailed(data)

    assert _paths(findings, "error") == [
        "tests.0.execution_environment.0.excluded_syscalls"
    ]


def test_a_wrong_typed_network_environment_field_is_an_error():
    data = _config(
        network_environment={"type": "docker_compose", "deploy_timeout": "soon"}
    )

    findings = ConfigService().validate_config_detailed(data)

    assert _paths(findings, "error") == ["tests.0.network_environment.deploy_timeout"]


def test_an_undeclared_execution_environment_key_is_a_warning():
    data = _config(execution_environment=[{"type": "strace", "no_such_field": 1}])

    findings = ConfigService().validate_config_detailed(data)

    assert any("no_such_field" in m for m in _messages(findings, "warning"))
    assert not _messages(findings, "error")


def test_validation_leaves_the_given_dict_unchanged():
    data = _config(execution_environment=[{"type": "strace"}])
    before = copy.deepcopy(data)

    ConfigService().validate_config_detailed(data)

    assert data == before


@pytest.mark.parametrize(
    ("data", "location"),
    [
        (
            _config(
                services={
                    "server": {"protocol": {"name": "quic", "role": "server"}},
                    "client": copy.deepcopy(_CLIENT),
                }
            ),
            "tests.0.services.server.implementation",
        ),
        (
            {
                "tests": [
                    {
                        "name": "Test1",
                        "services": {
                            "server": copy.deepcopy(_SERVER),
                            "client": copy.deepcopy(_CLIENT),
                        },
                    }
                ]
            },
            "tests.0.network_environment",
        ),
        (
            _config(
                services={
                    "server": {"implementation": {"name": "picoquic", "type": "iut"}},
                    "client": copy.deepcopy(_CLIENT),
                }
            ),
            "tests.0.services.server.protocol",
        ),
        (
            {
                "tests": [
                    {
                        "network_environment": {"type": "docker_compose"},
                        "services": {
                            "server": copy.deepcopy(_SERVER),
                            "client": copy.deepcopy(_CLIENT),
                        },
                    }
                ]
            },
            "tests.0.name",
        ),
    ],
    ids=["no_implementation", "no_network_environment", "no_protocol", "no_name"],
)
def test_a_missing_section_is_an_error_at_its_location(data, location):
    findings = ConfigService().validate_config_detailed(data)

    assert location in _paths(findings, "error")


def test_a_refused_build_keeps_the_business_rule_findings():
    data = _config(
        services={"server": copy.deepcopy(_SERVER)},
        execution_environment=[{"type": "strace", "excluded_syscalls": 5}],
    )

    findings = ConfigService().validate_config_detailed(data)

    assert _paths(findings, "error") == [
        "services",
        "tests.0.execution_environment.0.excluded_syscalls",
    ]
    assert "At least 2 services" in _messages(findings, "error")[0]
    assert any("No tester service defined" in m for m in _messages(findings, "warning"))


def test_a_refused_build_keeps_the_logging_check():
    data = _config(execution_environment=[{"type": "strace", "excluded_syscalls": 5}])
    data["logging"] = {"level": 5}

    findings = ConfigService().validate_config_detailed(data)

    assert "logging.level" in _paths(findings, "error")


def test_the_business_rule_warnings_come_before_the_build_warnings():
    iut_client = copy.deepcopy(_SERVER)
    iut_client["protocol"] = {"name": "quic", "role": "client", "target": "server"}
    data = _config(
        services={"server": copy.deepcopy(_SERVER), "iut_client": iut_client},
        stepz={"wait": 1},
    )

    warnings = _messages(ConfigService().validate_config_detailed(data), "warning")

    tester = [i for i, m in enumerate(warnings) if "No tester service defined" in m]
    undeclared = [i for i, m in enumerate(warnings) if "stepz" in m]
    assert tester, warnings
    assert undeclared, warnings
    assert max(tester) < min(undeclared), warnings


def test_a_fresh_process_applies_the_plugin_schemas(tmp_path):
    # A network environment's config class is found only through the plugin
    # registry, which plugin discovery fills.
    script = (
        "from panther.webapp.services.config_service import ConfigService\n"
        "data = {'tests': [{'name': 'Test1',"
        " 'network_environment': {'type': 'docker_compose', 'deploy_timeout': 'soon'},"
        f" 'services': {{'server': {_SERVER!r}, 'client': {_CLIENT!r}}}}}]}}\n"
        "for finding in ConfigService().validate_config_detailed(data):\n"
        "    print(finding.severity, finding.path)\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_REPO_ROOT,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert completed.returncode == 0, completed.stderr
    errors = [
        line for line in completed.stdout.splitlines() if line.startswith("error ")
    ]
    assert any("deploy_timeout" in line for line in errors), completed.stdout

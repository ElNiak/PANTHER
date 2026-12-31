"""Tests for extra field warning detection in builders."""

import importlib

import pytest

from panther.config.core.components.builders import ExperimentBuilder, ServiceBuilder
from panther.plugins.core.plugin_decorators import get_config_model
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (
    DockerComposeConfig,
)


class TestServiceBuilderExtraFieldWarnings:
    def test_protocol_extra_field_warns(self):
        builder = ServiceBuilder()
        service_dict = {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "server", "caca2": True},
            "ports": ["4443:4443"],
        }
        builder.build(service_dict, auto_fix=True)
        warnings = builder.context.warnings
        assert any("caca2" in w for w in warnings)

    def test_service_extra_field_warns(self):
        builder = ServiceBuilder()
        service_dict = {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "server"},
            "ports": ["4443:4443"],
            "caca": True,
        }
        builder.build(service_dict, auto_fix=True)
        warnings = builder.context.warnings
        assert any("caca" in w for w in warnings)

    def test_no_warning_for_valid_fields(self):
        builder = ServiceBuilder()
        service_dict = {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "server"},
            "ports": ["4443:4443"],
            "timeout": 120,
        }
        builder.build(service_dict, auto_fix=True)
        warnings = [w for w in builder.context.warnings if "Unknown field" in w]
        assert warnings == []


@pytest.fixture
def environments_registered():
    """Register the docker_compose and memcheck schemas, as plugin discovery does."""
    importlib.import_module(
        "panther.plugins.environments.network_environment.docker_compose.docker_compose"
    )
    importlib.import_module(
        "panther.plugins.environments.execution_environment.memcheck.memcheck"
    )
    assert get_config_model("docker_compose") is DockerComposeConfig
    assert get_config_model("memcheck", "execution_environment") is MemcheckConfig


def _unknown_field_warnings(network_environment, execution_environment=None):
    """Build a one-test experiment; return its 'Unknown field' context warnings."""
    test = {
        "name": "t",
        "network_environment": network_environment,
        "services": {
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
            }
        },
    }
    if execution_environment is not None:
        test["execution_environment"] = execution_environment
    builder = ExperimentBuilder()
    builder.build({"tests": [test]})
    return [w for w in builder.context.warnings if "Unknown field" in w]


@pytest.mark.usefixtures("environments_registered")
class TestExperimentBuilderEnvironmentWarnings:
    def test_network_environment_extra_field_warns(self):
        warnings = _unknown_field_warnings(
            {"type": "docker_compose", "service_prefix": 123}
        )

        assert warnings == [
            "Test 't': Unknown field 'service_prefix' in network environment "
            "configuration"
        ]

    def test_no_warning_for_a_declared_network_environment_field(self):
        warnings = _unknown_field_warnings(
            {"type": "docker_compose", "enable_ipv6": True}
        )

        assert warnings == []

    def test_execution_environment_extra_field_warns(self):
        warnings = _unknown_field_warnings(
            {"type": "docker_compose"},
            [{"type": "memcheck", "trace_all_syscalls": True}],
        )

        assert warnings == [
            "Test 't': Unknown field 'trace_all_syscalls' in execution environment "
            "configuration"
        ]

    def test_no_warning_for_a_declared_execution_environment_field(self):
        warnings = _unknown_field_warnings(
            {"type": "docker_compose"},
            [{"type": "memcheck", "track_origins": True}],
        )

        assert warnings == []

"""Tests for ServiceConfig after PR2 field merge, plus enums, constraints, and metadata."""

import logging
from typing import Optional

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.config.core.components.builders import ExperimentBuilder, ServiceBuilder
from panther.config.core.models.service import (
    ImplementationConfig,
    RestartPolicy,
    ServiceConfig,
)
from panther.plugins.core.plugin_config_resolver import PluginConfigResolver


class TestServiceConfigMergedFields:
    """ServiceConfig should have fields merged from ServicePluginConfig."""

    def test_has_docker_image(self):
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
        )
        assert sc.docker_image is None

    def test_has_build_from_source(self):
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
        )
        assert sc.build_from_source is True

    def test_has_source_repository(self):
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
        )
        assert sc.source_repository is None

    def test_no_plugin_config_field(self):
        assert "plugin_config" not in ServiceConfig.model_fields

    def test_no_get_plugin_config_method(self):
        assert not hasattr(ServiceConfig, "get_plugin_config")


class TestRestartPolicyEnum:
    def test_valid_values(self):
        for val in ["no", "always", "on-failure", "unless-stopped"]:
            assert RestartPolicy(val).value == val

    def test_invalid_value(self):
        with pytest.raises(ValueError):
            RestartPolicy("invalid")

    def test_service_config_accepts_string(self):
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            restart_policy="always",
        )
        # BaseConfig has use_enum_values=True, so the value is stored as a string
        assert sc.restart_policy == RestartPolicy.ALWAYS.value

    def test_service_config_default(self):
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
        )
        # A default is not validated, so it stays the member RestartPolicy.NO,
        # which equals its string value
        assert sc.restart_policy == RestartPolicy.NO.value

    @pytest.mark.parametrize("spelling", ["no", "off", "false"])
    def test_an_unquoted_no_from_yaml_loads_as_no(self, spelling):
        # YAML 1.1 reads each of these bare words as the boolean False
        raw = yaml.safe_load(f"restart_policy: {spelling}")
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            **raw,
        )
        # Stored as the plain string, as a quoted 'no' is
        assert type(sc.restart_policy) is str
        assert sc.restart_policy == "no"

    @pytest.mark.parametrize("spelling", ["yes", "on", "true", "~", "0", "0.0", "''"])
    def test_any_other_unquoted_value_is_still_refused(self, spelling):
        # YAML 1.1 reads yes, on and true as True, ~ as None, 0 and 0.0 as
        # numbers and '' as the empty string: only False is taken as 'no'
        raw = yaml.safe_load(f"restart_policy: {spelling}")
        with pytest.raises(ValidationError, match="restart_policy"):
            ServiceConfig(
                implementation={"name": "test", "type": "iut"},
                protocol={"name": "quic", "role": "server"},
                **raw,
            )


class TestServiceFieldConstraints:
    def test_port_too_high(self):
        with pytest.raises(
            ValidationError, match=r"network\.port\n.*less than or equal to 65535"
        ):
            ServiceConfig(
                implementation={"name": "test", "type": "iut"},
                protocol={"name": "quic", "role": "server"},
                network={"port": 99999},
            )

    def test_port_zero(self):
        with pytest.raises(
            ValidationError, match=r"network\.port\n.*greater than or equal to 1"
        ):
            ServiceConfig(
                implementation={"name": "test", "type": "iut"},
                protocol={"name": "quic", "role": "server"},
                network={"port": 0},
            )

    def test_timeout_too_high(self):
        with pytest.raises(
            ValidationError, match=r"timeout\n.*less than or equal to 86400"
        ):
            ServiceConfig(
                implementation={"name": "test", "type": "iut"},
                protocol={"name": "quic", "role": "server"},
                timeout=100000,
            )

    def test_protocol_name_empty(self):
        with pytest.raises(
            ValidationError, match=r"protocol\.name\n.*at least 1 character"
        ):
            ServiceConfig(
                implementation={"name": "test", "type": "iut"},
                protocol={"name": "", "role": "server"},
            )

    def test_impl_name_empty(self):
        with pytest.raises(
            ValidationError, match=r"implementation\.name\n.*at least 1 character"
        ):
            ServiceConfig(
                implementation={"name": "", "type": "iut"},
                protocol={"name": "quic", "role": "server"},
            )


class TestServiceConfigSecondaryEndpoints:
    """ServiceConfig should support optional secondary_endpoints (Path α)."""

    def test_secondary_endpoints_default_empty(self):
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
        )
        assert sc.secondary_endpoints == {}

    def test_secondary_endpoints_round_trip(self):
        sc = ServiceConfig.model_validate(
            {
                "implementation": {"name": "test", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
                "secondary_endpoints": {"bgp_c": "10.0.0.2"},
            }
        )
        assert sc.secondary_endpoints == {"bgp_c": "10.0.0.2"}
        payload = sc.model_dump()
        assert payload["secondary_endpoints"] == {"bgp_c": "10.0.0.2"}
        rebuilt = ServiceConfig.model_validate(payload)
        assert rebuilt.secondary_endpoints == {"bgp_c": "10.0.0.2"}

    def test_secondary_endpoints_extra_allow_typed(self):
        # Confirm the field is typed (an attribute), not silently accepted via extra="allow".
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            secondary_endpoints={"bgp_c": "10.0.0.2"},
        )
        # If the field weren't declared, the kwarg would raise TypeError or be silently
        # accepted as an extra. Direct attribute access proves it's a real field.
        assert isinstance(sc.secondary_endpoints, dict)
        assert sc.secondary_endpoints["bgp_c"] == "10.0.0.2"

    @pytest.mark.parametrize(
        "endpoints",
        [{}, {"bgp_c": "10.0.0.2"}, {"bgp_c": "10.0.0.2", "bgp_d": "172.30.0.5"}],
    )
    def test_ipv4_addresses_and_an_empty_mapping_load_as_written(self, endpoints):
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            secondary_endpoints=endpoints,
        )
        assert sc.secondary_endpoints == endpoints

    @pytest.mark.parametrize(
        "address", ["not-an-ip", "", "10.0.0.256", "10.0.0.2/24", "fd00::2"]
    )
    def test_an_address_that_is_not_ipv4_is_refused_naming_the_endpoint(self, address):
        with pytest.raises(ValidationError) as refusal:
            ServiceConfig(
                implementation={"name": "test", "type": "iut"},
                protocol={"name": "quic", "role": "server"},
                secondary_endpoints={"bgp_a": "10.0.0.3", "bgp_c": address},
            )
        (error,) = refusal.value.errors()
        assert error["loc"] == ("secondary_endpoints",)
        assert "secondary_endpoints entry 'bgp_c'" in error["msg"]
        assert f"holds {address!r}, which is not an IPv4 address" in error["msg"]
        assert "'bgp_a'" not in error["msg"]

    def test_a_refused_assignment_keeps_the_old_endpoints(self):
        sc = ServiceConfig(
            implementation={"name": "test", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            secondary_endpoints={"bgp_c": "10.0.0.2"},
        )
        with pytest.raises(ValidationError, match="secondary_endpoints entry"):
            sc.secondary_endpoints = {"bgp_c": "not-an-ip"}
        assert sc.secondary_endpoints == {"bgp_c": "10.0.0.2"}

    @pytest.mark.usefixtures("home_in_tmp_path")
    def test_a_config_with_a_bad_address_is_refused_at_load(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """tests:
  - name: "endpoint check"
    network_environment:
      type: docker_compose
    services:
      ivy_tester:
        secondary_endpoints:
          bgp_c: not-an-ip
        implementation:
          name: endpoint_probe_tester
          type: testers
        protocol:
          name: quic
          version: rfc9000
          role: server
"""
        )

        with pytest.raises(ValueError) as refusal:
            ConfigurationManager().load_full_config(str(config_file))

        message = str(refusal.value)
        for name in ("'endpoint check'", "'ivy_tester'", "'bgp_c'", "'not-an-ip'"):
            assert name in message
        assert "is not an IPv4 address" in message


class _RecordList(logging.Handler):
    """Keep every record it is handed."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def restart_warnings():
    """Collect the panther.config WARNING lines that name a restart_policy.

    PANTHER's logger factory can turn the logger's propagation off, so the lines
    are read from a handler of its own; the logger's level and disabled flag
    are restored afterwards.
    """
    logger = logging.getLogger("panther.config")
    handler = _RecordList()
    saved_level, saved_disabled = logger.level, logger.disabled
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    logger.addHandler(handler)
    try:
        yield lambda: [
            r.getMessage()
            for r in handler.records
            if r.levelno == logging.WARNING and "restart_policy" in r.getMessage()
        ]
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        logger.disabled = saved_disabled


@pytest.fixture
def home_in_tmp_path(tmp_path, monkeypatch):
    """Keep load_full_config's user-level state under tmp_path, not the real home."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


IMPLEMENTATION = "restart_probe_tester"


class AlwaysRestartingTesterConfig(ServiceConfig):
    """A typed tester config whose restart_policy defaults to ``always``."""

    restart_policy: RestartPolicy = RestartPolicy.ALWAYS


class UnsetRestartTesterConfig(ServiceConfig):
    """A typed tester config whose restart_policy defaults to None."""

    restart_policy: Optional[RestartPolicy] = None


@pytest.fixture
def typed_tester_class(monkeypatch):
    """Resolve every service's config class to AlwaysRestartingTesterConfig."""
    monkeypatch.setattr(
        PluginConfigResolver,
        "resolve_service_config_class",
        lambda resolver, service_type, protocol, name: AlwaysRestartingTesterConfig,
    )


def service_entry(implementation_type, **fields):
    """A raw service entry, as a test's YAML services block holds it.

    Its implementation name resolves to no plugin's config class, so the
    builder builds a plain ServiceConfig whether or not plugins are installed.
    """
    return {
        "implementation": {"name": IMPLEMENTATION, "type": implementation_type},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        **fields,
    }


def build_one_test(services, network_environment="docker_compose"):
    """Build an experiment of one test named 'restart check'; return the builder."""
    builder = ExperimentBuilder()
    builder.build(
        {
            "tests": [
                {
                    "name": "restart check",
                    "network_environment": {"type": network_environment},
                    "services": services,
                }
            ]
        }
    )
    return builder


EFFECTS = [
    "re-runs setup",
    "truncates the collected phase logs",
    "takes the exited IUT's IP",
    "the verdict comes from the last pass that started the test",
    "never seen as exited",
]

TYPED_TESTER_YAML = """tests:
  - name: "typed tester"
    network_environment:
      type: docker_compose
    services:
      ivy_server:
        implementation:
          name: restart_probe_tester
          type: testers
        protocol:
          name: quic
          version: rfc9000
          role: server
"""


class TestTesterRestartPolicyWarning:
    """A Docker Compose tester whose restart_policy is not 'no' is warned about."""

    @pytest.mark.parametrize(
        "policy", ["always", "on-failure", "unless-stopped", "ALWAYS"]
    )
    def test_each_restarting_tester_is_named_once_per_build(
        self, restart_warnings, policy
    ):
        builder = build_one_test(
            {
                "ivy_client_a": service_entry("testers", restart_policy=policy),
                "ivy_client_b": service_entry("testers", restart_policy=policy),
            }
        )

        lines = restart_warnings()
        assert len(lines) == 2
        for service_name, line in zip(["ivy_client_a", "ivy_client_b"], lines):
            assert "'restart check'" in line
            assert repr(service_name) in line
            assert repr(policy.lower()) in line
            for effect in EFFECTS:
                assert effect in line
        assert [w for w in builder.context.warnings if "restart_policy" in w] == lines

    @pytest.mark.parametrize(
        "network_environment", ["shadow_ns", "localhost_single_container"]
    )
    def test_no_warning_where_restart_policy_is_not_rendered(
        self, restart_warnings, network_environment
    ):
        build_one_test(
            {"ivy_server": service_entry("testers", restart_policy="always")},
            network_environment,
        )

        assert restart_warnings() == []

    @pytest.mark.parametrize(
        ("implementation_type", "fields"),
        [
            ("testers", {}),
            ("testers", {"restart_policy": "no"}),
            ("iut", {"restart_policy": "always"}),
        ],
    )
    def test_no_warning_without_a_restarting_tester(
        self, restart_warnings, implementation_type, fields
    ):
        build_one_test({"server": service_entry(implementation_type, **fields)})

        assert restart_warnings() == []

    def test_a_typed_tester_with_no_restart_policy_builds_without_a_warning(
        self, restart_warnings, monkeypatch
    ):
        monkeypatch.setattr(
            PluginConfigResolver,
            "resolve_service_config_class",
            lambda resolver, service_type, protocol, name: UnsetRestartTesterConfig,
        )

        builder = build_one_test({"ivy_server": service_entry("testers")})

        assert restart_warnings() == []
        assert not [w for w in builder.context.warnings if "restart_policy" in w]

    def test_constructing_or_copying_a_service_config_does_not_warn(
        self, restart_warnings
    ):
        service = ServiceConfig(**service_entry("testers", restart_policy="always"))
        service.clone()
        service.merge({})
        ServiceConfig.model_validate(service.model_dump())

        assert restart_warnings() == []

    def test_a_service_the_builder_makes_a_tester_after_construction_is_warned_about(
        self, restart_warnings, monkeypatch
    ):
        build = ServiceBuilder.build_with_port_registry

        def build_then_make_a_tester(builder, *args, **kwargs):
            service = build(builder, *args, **kwargs)
            service.implementation = ImplementationConfig(
                name=IMPLEMENTATION, type="testers"
            )
            return service

        monkeypatch.setattr(
            ServiceBuilder, "build_with_port_registry", build_then_make_a_tester
        )
        build_one_test({"ivy_server": service_entry("iut", restart_policy="always")})

        lines = restart_warnings()
        assert len(lines) == 1
        assert "'ivy_server'" in lines[0]

    @pytest.mark.usefixtures("home_in_tmp_path", "typed_tester_class")
    def test_a_typed_tester_restarting_by_default_is_warned_about_at_load(
        self, restart_warnings, tmp_path
    ):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(TYPED_TESTER_YAML)

        _, experiment = ConfigurationManager().load_full_config(str(config_file))

        service = experiment.tests[0].services["ivy_server"]
        assert type(service) is AlwaysRestartingTesterConfig
        assert RestartPolicy(service.restart_policy) is RestartPolicy.ALWAYS
        lines = restart_warnings()
        assert len(lines) == 1
        assert "'typed tester'" in lines[0]
        assert "'ivy_server'" in lines[0]
        assert "'always'" in lines[0]

#!/usr/bin/env python3.10
"""Tests for Rust QUIC base service manager against real PANTHER implementations.

Tests the real RustQUICServiceManager and BaseQUICServiceManager classes.
IO boundaries (filesystem for templates directory) are mocked; all PANTHER
imports are real.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from panther.config.core.models.service import (
    ImplementationConfig,
    ImplementationType,
    ProtocolConfig,
    ProtocolRole,
    ServiceConfig,
)
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.services.base.quic_service_base import BaseQUICServiceManager
from panther.plugins.services.base.rust_quic_base import RustQUICServiceManager

pytestmark = [pytest.mark.rust_quic]


# ---------------------------------------------------------------------------
# Helpers: minimal config objects and concrete subclass
# ---------------------------------------------------------------------------


def _make_protocol(
    name: str = "quic",
    version: str = "rfc9000",
    role: ProtocolRole = ProtocolRole.SERVER,
    target: str | None = None,
) -> ProtocolConfig:
    """Create a ProtocolConfig for testing."""
    kwargs: Dict[str, Any] = {"name": name, "version": version, "role": role}
    if target is not None:
        kwargs["target"] = target
    return ProtocolConfig(**kwargs)


def _make_service_config(
    impl_name: str = "test_rust_impl",
    impl_type: ImplementationType = ImplementationType.IUT,
    protocol: ProtocolConfig | None = None,
    timeout: int = 60,
    service_name: str = "test_rust_server",
) -> ServiceConfig:
    """Create a ServiceConfig with a .name attribute for testing."""
    if protocol is None:
        protocol = _make_protocol()
    impl = ImplementationConfig(name=impl_name, type=impl_type)
    sc = ServiceConfig(implementation=impl, protocol=protocol, timeout=timeout)
    # IServiceManager.__init__ reads service_config_to_test.name
    sc.name = service_name
    return sc


class ConcreteRustQuicManager(RustQUICServiceManager):
    """Concrete subclass that implements all abstract methods for testing."""

    CARGO_BIN = "rust-quic-bin"

    def _get_implementation_name(self) -> str:
        return "test_rust_impl"

    def _get_cargo_bin_name(self) -> str:
        return self.CARGO_BIN

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        return []

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        return []

    def handle_event(self, event: Any) -> None:
        pass


@pytest.fixture()
def server_protocol() -> ProtocolConfig:
    """ProtocolConfig for a QUIC server."""
    return _make_protocol(role=ProtocolRole.SERVER)


@pytest.fixture()
def client_protocol() -> ProtocolConfig:
    """ProtocolConfig for a QUIC client."""
    return _make_protocol(role=ProtocolRole.CLIENT, target="server")


@pytest.fixture()
def server_manager(server_protocol: ProtocolConfig) -> ConcreteRustQuicManager:
    """Create a ConcreteRustQuicManager configured as server."""
    sc = _make_service_config(protocol=server_protocol, service_name="rust_server")
    with patch("os.path.isdir", return_value=False):
        return ConcreteRustQuicManager(
            service_config_to_test=sc,
            service_type=ImplementationType.IUT,
            protocol=server_protocol,
            implementation_name="test_rust_impl",
        )


@pytest.fixture()
def client_manager(client_protocol: ProtocolConfig) -> ConcreteRustQuicManager:
    """Create a ConcreteRustQuicManager configured as client."""
    sc = _make_service_config(protocol=client_protocol, service_name="rust_client")
    with patch("os.path.isdir", return_value=False):
        return ConcreteRustQuicManager(
            service_config_to_test=sc,
            service_type=ImplementationType.IUT,
            protocol=client_protocol,
            implementation_name="test_rust_impl",
        )


# ---------------------------------------------------------------------------
# Test: Initialization and type hierarchy
# ---------------------------------------------------------------------------


class TestRustQUICInitialization:
    """Test RustQUICServiceManager initialization and inheritance."""

    def test_isinstance_checks(self, server_manager: ConcreteRustQuicManager) -> None:
        """Manager is an instance of the full class hierarchy."""
        assert isinstance(server_manager, RustQUICServiceManager)
        assert isinstance(server_manager, BaseQUICServiceManager)

    def test_implementation_name(self, server_manager: ConcreteRustQuicManager) -> None:
        """Implementation name is set from _get_implementation_name()."""
        assert server_manager.implementation_name == "test_rust_impl"

    def test_protocol_name(self, server_manager: ConcreteRustQuicManager) -> None:
        """Protocol name is set to 'quic'."""
        assert server_manager.protocol_name == "quic"

    def test_service_name_from_config(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """Service name comes from service_config_to_test.name."""
        assert server_manager.service_name == "rust_server"

    def test_role_from_protocol(self, server_manager: ConcreteRustQuicManager) -> None:
        """Role is derived from protocol config."""
        assert server_manager.role == "server"

    def test_client_role(self, client_manager: ConcreteRustQuicManager) -> None:
        """Client role is set correctly."""
        assert client_manager.role == "client"

    def test_binary_name_delegates_to_cargo_bin_name(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """_get_binary_name() delegates to _get_cargo_bin_name()."""
        assert server_manager._get_binary_name() == "rust-quic-bin"
        assert server_manager._get_binary_name() == server_manager._get_cargo_bin_name()

    def test_binary_path_without_working_dir(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """Without working_dir, _get_binary_path() returns just the binary name."""
        assert server_manager._get_binary_path() == "rust-quic-bin"

    def test_binary_path_with_working_dir(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """With working_dir, _get_binary_path() returns full path."""
        server_manager.working_dir = "/opt/rust-quic"
        assert server_manager._get_binary_path() == "/opt/rust-quic/rust-quic-bin"

    def test_is_tester_false_for_iut(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """IUT service managers report is_tester() as False."""
        assert server_manager.is_tester() is False

    def test_is_server_and_is_client(
        self,
        server_manager: ConcreteRustQuicManager,
        client_manager: ConcreteRustQuicManager,
    ) -> None:
        """is_server() and is_client() reflect the role."""
        assert server_manager.is_server() is True
        assert server_manager.is_client() is False
        assert client_manager.is_server() is False
        assert client_manager.is_client() is True

    def test_implementation_manager_is_never_tester(
        self, server_protocol: ProtocolConfig
    ) -> None:
        """IImplementationManager.is_tester() always returns False by design.

        Even when service_type is TESTERS, IImplementationManager overrides
        IServiceManager.is_tester() to always return False because IUT
        implementation managers are not testers.
        """
        sc = _make_service_config(
            impl_type=ImplementationType.TESTERS,
            protocol=server_protocol,
            service_name="rust_tester",
        )
        with patch("os.path.isdir", return_value=False):
            mgr = ConcreteRustQuicManager(
                service_config_to_test=sc,
                service_type=ImplementationType.TESTERS,
                protocol=server_protocol,
                implementation_name="test_rust_impl",
            )
        # IImplementationManager hardcodes is_tester() = False
        assert mgr.is_tester() is False


# ---------------------------------------------------------------------------
# Test: _extract_common_params (Rust override adds rust_log, rust_backtrace)
# ---------------------------------------------------------------------------


class TestRustExtractCommonParams:
    """Test Rust-specific parameter extraction."""

    def test_default_params(self, server_manager: ConcreteRustQuicManager) -> None:
        """Default params include both base QUIC and Rust-specific keys."""
        params = server_manager._extract_common_params()
        # Base keys
        assert params["host"] == "localhost"
        assert params["port"] == 4443
        assert params["cert_dir"] == "/opt/certs"
        assert params["version"] == "rfc9000"
        # Rust-specific keys
        assert params["rust_log"] == "info"
        assert params["rust_backtrace"] == "1"

    def test_custom_params(self, server_manager: ConcreteRustQuicManager) -> None:
        """Custom kwargs override defaults."""
        params = server_manager._extract_common_params(
            host="192.168.1.1",
            port=8443,
            rust_log="debug",
            rust_backtrace="0",
        )
        assert params["host"] == "192.168.1.1"
        assert params["port"] == 8443
        assert params["rust_log"] == "debug"
        assert params["rust_backtrace"] == "0"

    def test_cert_params(self, server_manager: ConcreteRustQuicManager) -> None:
        """Certificate-related params are extracted."""
        params = server_manager._extract_common_params(
            cert_file="/certs/server.crt",
            key_file="/certs/server.key",
        )
        assert params["cert_file"] == "/certs/server.crt"
        assert params["key_file"] == "/certs/server.key"


# ---------------------------------------------------------------------------
# Test: Rust runtime variables in the container environment
# ---------------------------------------------------------------------------


def _make_manager_with_version_env(
    protocol: ProtocolConfig, env: Dict[str, str]
) -> ConcreteRustQuicManager:
    """Build a manager whose version configuration sets ``env``."""
    impl = ImplementationConfig(
        name="test_rust_impl",
        type=ImplementationType.IUT,
        version_config={"env": env},
    )
    sc = ServiceConfig(implementation=impl, protocol=protocol, timeout=60)
    sc.name = "rust_server"
    with patch("os.path.isdir", return_value=False):
        return ConcreteRustQuicManager(
            service_config_to_test=sc,
            service_type=ImplementationType.IUT,
            protocol=protocol,
            implementation_name="test_rust_impl",
        )


class TestRustEnvironmentDefaults:
    """The constructor puts the Rust runtime defaults into ``environments``."""

    def test_defaults_in_environments(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """A new manager's environments carry RUST_LOG=info and RUST_BACKTRACE=1."""
        assert server_manager.environments["RUST_LOG"] == "info"
        assert server_manager.environments["RUST_BACKTRACE"] == "1"

    def test_client_gets_the_defaults_too(
        self, client_manager: ConcreteRustQuicManager
    ) -> None:
        """The defaults do not depend on the role."""
        assert client_manager.environments["RUST_LOG"] == "info"
        assert client_manager.environments["RUST_BACKTRACE"] == "1"

    def test_version_config_value_wins(self, server_protocol: ProtocolConfig) -> None:
        """A version configuration's RUST_LOG is kept; RUST_BACKTRACE still defaults."""
        mgr = _make_manager_with_version_env(server_protocol, {"RUST_LOG": "debug"})
        assert mgr.environments["RUST_LOG"] == "debug"
        assert mgr.environments["RUST_BACKTRACE"] == "1"

    def test_version_config_backtrace_wins(
        self, server_protocol: ProtocolConfig
    ) -> None:
        """A version configuration's RUST_BACKTRACE is kept; RUST_LOG still defaults."""
        mgr = _make_manager_with_version_env(
            server_protocol, {"RUST_BACKTRACE": "full"}
        )
        assert mgr.environments["RUST_BACKTRACE"] == "full"
        assert mgr.environments["RUST_LOG"] == "info"


# ---------------------------------------------------------------------------
# Test: a service's YAML environment over the version file and the defaults
# ---------------------------------------------------------------------------

MANAGER_LOGGER = f"{ConcreteRustQuicManager.__module__}.ConcreteRustQuicManager"


class _LineCollector(logging.Handler):
    """Keep the level name and message of every record a logger emits."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: List[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.levelname, record.getMessage()))


@pytest.fixture()
def manager_records():
    """Return the (level, message) pairs the test manager's logger emits.

    The factory configures the logger first, since its first configuration
    clears the handlers a test attached before it.
    """
    logger = LoggerFactory.get_logger(MANAGER_LOGGER)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _LineCollector()
    logger.addHandler(collector)
    yield collector.records
    logger.removeHandler(collector)
    logger.setLevel(level)


def _make_manager_with_yaml_env(
    protocol: ProtocolConfig,
    environment: Dict[str, str],
    version_env: Dict[str, str] | None = None,
    version_config: Dict[str, Any] | None = None,
) -> ConcreteRustQuicManager:
    """Build a manager whose service sets ``environment`` in its YAML.

    ``version_env`` becomes the version configuration's ``env``;
    ``version_config`` is the whole version configuration, taken as given.
    Without either the implementation has no version configuration.
    """
    impl_kwargs: Dict[str, Any] = {
        "name": "test_rust_impl",
        "type": ImplementationType.IUT,
    }
    if version_env is not None:
        impl_kwargs["version_config"] = {"env": version_env}
    if version_config is not None:
        impl_kwargs["version_config"] = version_config
    sc = ServiceConfig(
        implementation=ImplementationConfig(**impl_kwargs),
        protocol=protocol,
        timeout=60,
        environment=environment,
    )
    sc.name = "rust_server"
    with patch("os.path.isdir", return_value=False):
        return ConcreteRustQuicManager(
            service_config_to_test=sc,
            service_type=ImplementationType.IUT,
            protocol=protocol,
            implementation_name="test_rust_impl",
        )


def _warnings(records: List[tuple[str, str]]) -> List[str]:
    return [message for level, message in records if level == "WARNING"]


class _Unprintable:
    """A version file value that cannot be read as text."""

    def __str__(self) -> str:
        raise ValueError("no text")


class TestYamlEnvironment:
    """A service's YAML environment beats the version file and the Rust defaults.

    It loses to the keys PANTHER computes, and a key PANTHER replaces is named
    in one WARNING.
    """

    def test_yaml_rust_log_beats_the_default(
        self, server_protocol: ProtocolConfig
    ) -> None:
        mgr = _make_manager_with_yaml_env(server_protocol, {"RUST_LOG": "debug"})
        assert mgr.environments["RUST_LOG"] == "debug"
        assert mgr.environments["RUST_BACKTRACE"] == "1"

    def test_yaml_rust_log_beats_the_version_file(
        self, server_protocol: ProtocolConfig
    ) -> None:
        mgr = _make_manager_with_yaml_env(
            server_protocol, {"RUST_LOG": "debug"}, version_env={"RUST_LOG": "warn"}
        )
        assert mgr.environments["RUST_LOG"] == "debug"

    def test_yaml_key_without_a_version_config_is_kept(
        self, server_protocol: ProtocolConfig
    ) -> None:
        mgr = _make_manager_with_yaml_env(server_protocol, {"PROBE_KEY": "probe"})
        assert mgr.environments["PROBE_KEY"] == "probe"

    def test_yaml_source_dir_feeds_the_computed_paths(
        self, server_protocol: ProtocolConfig
    ) -> None:
        mgr = _make_manager_with_yaml_env(
            server_protocol, {"SOURCE_DIR": "/srv"}, version_env={"SOURCE_DIR": "/opt"}
        )
        assert mgr.environments["SOURCE_DIR"] == "/srv"
        assert mgr.environments["PROOTPATH"] == "/srv"
        assert mgr.environments["ROOTPATH"] == "/srv"

    def test_yaml_role_loses_to_the_configured_role(
        self, server_protocol: ProtocolConfig
    ) -> None:
        mgr = _make_manager_with_yaml_env(
            server_protocol, {"ROLE": "client", "IS_CLIENT": "1"}
        )
        assert mgr.environments["ROLE"] == "server"
        assert mgr.environments["IS_CLIENT"] == "0"

    def test_one_warning_names_each_replaced_key(
        self, server_protocol: ProtocolConfig, manager_records
    ) -> None:
        _make_manager_with_yaml_env(
            server_protocol,
            {
                "ROLE": "client",
                "IS_CLIENT": "1",
                "PROOTPATH": "/p",
                "ROOTPATH": "/r",
                "MODEL_TYPE": "system",
                "RUST_LOG": "debug",
            },
            version_env={"SOURCE_DIR": "/opt"},
        )
        warnings = _warnings(manager_records)
        assert len(warnings) == 1
        assert "rust_server" in warnings[0]
        for key in ["ROLE", "IS_CLIENT", "PROOTPATH", "ROOTPATH", "MODEL_TYPE"]:
            assert key in warnings[0]
        assert "RUST_LOG" not in warnings[0]
        # Key names only, never a YAML value.
        assert "/p" not in warnings[0]
        assert "system" not in warnings[0]

    def test_no_warning_for_a_key_panther_keeps_or_does_not_compute(
        self, server_protocol: ProtocolConfig, manager_records
    ) -> None:
        # Without a version configuration PANTHER computes no paths, so the
        # YAML ROOTPATH stays; the YAML ROLE equals the computed one.
        mgr = _make_manager_with_yaml_env(
            server_protocol, {"ROLE": "server", "ROOTPATH": "/r", "RUST_LOG": "debug"}
        )
        assert mgr.environments["ROOTPATH"] == "/r"
        assert _warnings(manager_records) == []
        # The capture works: the build logged its lines at DEBUG.
        assert any(level == "DEBUG" for level, _ in manager_records)

    @pytest.mark.parametrize("env", [None, ["RUST_LOG=warn"]], ids=["null", "list"])
    def test_a_version_env_that_is_not_a_mapping_reads_as_empty(
        self, server_protocol: ProtocolConfig, manager_records, env: Any
    ) -> None:
        mgr = _make_manager_with_yaml_env(
            server_protocol,
            {"ROLE": "client", "RUST_LOG": "debug"},
            version_config={"env": env},
        )
        assert mgr.environments["RUST_LOG"] == "debug"
        assert mgr.environments["ROLE"] == "server"
        assert mgr.environments["IS_CLIENT"] == "0"
        # The rest of the loader ran: the paths and the model type are set.
        assert mgr.environments["PROOTPATH"] == "/opt"
        assert mgr.environments["ROOTPATH"] == "/opt"
        assert mgr.environments["MODEL_TYPE"] == "protocol"
        warnings = _warnings(manager_records)
        assert len(warnings) == 2
        env_warnings = [m for m in warnings if "version configuration" in m]
        assert len(env_warnings) == 1
        assert "rust_server" in env_warnings[0]
        assert " env " in env_warnings[0]
        assert ("(null)" if env is None else "(list)") in env_warnings[0]
        assert "RUST_LOG=warn" not in env_warnings[0]
        replaced = [m for m in warnings if m not in env_warnings]
        assert "ROLE" in replaced[0]
        assert "IS_CLIENT" not in replaced[0]

    def test_a_key_the_loader_never_wrote_is_not_named_replaced(
        self, server_protocol: ProtocolConfig, manager_records
    ) -> None:
        # The version file's value cannot be read as text, so the loader stops
        # before the YAML merge and the role keys.
        mgr = _make_manager_with_yaml_env(
            server_protocol,
            {"ROLE": "client", "RUST_LOG": "debug"},
            version_config={"env": {"BROKEN": _Unprintable()}},
        )
        assert "ROLE" not in mgr.environments
        warnings = _warnings(manager_records)
        assert all("ROLE" not in message for message in warnings)
        # The capture works: the loader's failure is logged at WARNING.
        assert any("Failed to load" in message for message in warnings)

    def test_the_merge_debug_line_names_each_key_and_no_value(
        self, server_protocol: ProtocolConfig, manager_records
    ) -> None:
        _make_manager_with_yaml_env(server_protocol, {"API_TOKEN": "tok-123"})
        merge_lines = [
            message
            for level, message in manager_records
            if level == "DEBUG" and "from the YAML environment" in message
        ]
        assert len(merge_lines) == 1
        assert "API_TOKEN" in merge_lines[0]
        assert all("tok-123" not in message for _, message in manager_records)


# ---------------------------------------------------------------------------
# Test: get_supported_features (Rust adds memory_safety, async, tokio, performance)
# ---------------------------------------------------------------------------


class TestRustSupportedFeatures:
    """Test Rust-specific feature support declarations."""

    def test_base_quic_features_present(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """Base QUIC features (client, server, 0rtt, etc.) are present."""
        features = server_manager.get_supported_features()
        assert features["client"] is True
        assert features["server"] is True
        assert features["0rtt"] is True
        assert features["qlog"] is True

    def test_rust_specific_features_present(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """Rust-specific features are added by the Rust subclass."""
        features = server_manager.get_supported_features()
        assert features["memory_safety"] is True
        assert features["async"] is True
        assert features["tokio"] is True
        assert features["performance"] is True

    def test_multipath_default_false(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """Multipath is False by default."""
        features = server_manager.get_supported_features()
        assert features["multipath"] is False


# ---------------------------------------------------------------------------
# Test: output patterns (QUIC-specific)
# ---------------------------------------------------------------------------


class TestOutputPatterns:
    """Test output pattern generation for QUIC protocol."""

    def test_quic_output_patterns_include_qlog(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """QUIC services include qlog in their output patterns."""
        patterns = server_manager.get_output_patterns()
        pattern_types = [p[0] for p in patterns]
        assert "qlog" in pattern_types

    def test_quic_output_patterns_include_pcap(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """QUIC services include pcap in their output patterns."""
        patterns = server_manager.get_output_patterns()
        pattern_types = [p[0] for p in patterns]
        assert "pcap" in pattern_types

    def test_standard_output_patterns_present(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """Standard stdout/stderr patterns are always present."""
        patterns = server_manager.get_output_patterns()
        pattern_types = [p[0] for p in patterns]
        assert "stdout" in pattern_types
        assert "stderr" in pattern_types


# ---------------------------------------------------------------------------
# Test: integration scenarios
# ---------------------------------------------------------------------------


class TestRustQUICIntegration:
    """Integration tests combining multiple real API calls."""

    def test_rust_env_vars_map_a_rust_log_parameter(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """_build_rust_env_vars maps a rust_log parameter to RUST_LOG.

        No run passes the rust_log keyword: a run's RUST_LOG comes from the
        service's YAML environment or its version configuration's env, else
        the default info.
        """
        params = server_manager._extract_common_params(
            host="0.0.0.0",
            port=4443,
            cert_file="/certs/cert.pem",
            key_file="/certs/key.pem",
            rust_log="debug",
        )

        # Check Rust params extracted
        assert params["rust_log"] == "debug"
        assert params["rust_backtrace"] == "1"

        env = server_manager._build_rust_env_vars(params)
        assert env["RUST_LOG"] == "debug"

    def test_features_combine_base_and_rust(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """Supported features combine base QUIC and Rust-specific features."""
        features = server_manager.get_supported_features()

        # Base QUIC features
        assert features["client"] is True
        assert features["server"] is True
        assert features["0rtt"] is True

        # Rust-specific features
        assert features["memory_safety"] is True
        assert features["tokio"] is True

        # Total features should be > base features alone
        assert len(features) >= 10


# ---------------------------------------------------------------------------
# Test: string representation (StringRepresentationMixin)
# ---------------------------------------------------------------------------


class TestStringRepresentation:
    """Test __str__ and __repr__ from StringRepresentationMixin."""

    def test_str_includes_class_name(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """String representation includes the class name."""
        s = str(server_manager)
        assert "ConcreteRustQuicManager" in s

    def test_str_includes_implementation(
        self, server_manager: ConcreteRustQuicManager
    ) -> None:
        """String representation includes implementation name."""
        s = str(server_manager)
        assert "test_rust_impl" in s

    def test_repr_matches_str(self, server_manager: ConcreteRustQuicManager) -> None:
        """repr() and str() return the same value."""
        assert repr(server_manager) == str(server_manager)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

"""Unit tests for BaseQUICServiceManager."""

from typing import List
from unittest.mock import MagicMock

from panther.core.events.base.event_base import BaseEvent
from panther.plugins.services.base.python_quic_base import PythonQUICServiceManager
from panther.plugins.services.base.quic_service_base import BaseQUICServiceManager
from panther.plugins.services.base.rust_quic_base import RustQUICServiceManager

# A run command builder and the helpers only it called, which no QUIC base keeps.
RUN_COMMAND_BUILDER = (
    "generate_run_command",
    "_build_server_args",
    "_build_client_args",
    "_map_version",
)


class TestQUICImplementation(BaseQUICServiceManager):
    """Test implementation of BaseQUICServiceManager."""

    def _get_implementation_name(self) -> str:
        return "testquic"

    def _get_binary_name(self) -> str:
        return "testquic_demo"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        return []

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        return []

    def handle_event(self, event: BaseEvent) -> None:
        pass


def _make_mock_service_config(role="client"):
    """Create a mock service config suitable for BaseQUICServiceManager."""
    config = MagicMock()
    config.name = "test_service"
    config.protocol.name = "quic"
    config.protocol.version = "rfc9000"
    config.protocol.role = role
    config.protocol.target = "localhost"
    config.timeout = 60
    config.implementation.version_config = None
    config.implementation.use_system_models = False
    return config


def _make_mock_protocol():
    """Create a mock protocol config."""
    protocol = MagicMock()
    protocol.name = "quic"
    protocol.version = "rfc9000"
    protocol.role = "client"
    protocol.target = "localhost"
    return protocol


class TestBaseQUICServiceManager:
    """Test cases for BaseQUICServiceManager."""

    def setup_method(self):
        """Set up test fixtures."""
        service_config = _make_mock_service_config("client")
        protocol = _make_mock_protocol()
        self.manager = TestQUICImplementation(
            service_config_to_test=service_config,
            service_type="iut",
            protocol=protocol,
            implementation_name="testquic",
        )

    def test_initialization(self):
        """Test proper initialization of base class."""
        assert self.manager.protocol_name == "quic"
        assert self.manager.implementation_name == "testquic"
        assert self.manager.service_name == "test_service"
        assert self.manager.role == "client"

    def test_extract_common_params_defaults(self):
        """Test extraction of common parameters with defaults."""
        params = self.manager._extract_common_params()

        assert params["host"] == "localhost"
        assert params["port"] == 4443
        assert params["cert_dir"] == "/opt/certs"
        assert params["key_file"] == "/opt/certs/key.pem"
        assert params["cert_file"] == "/opt/certs/cert.pem"
        assert params["version"] == "rfc9000"
        assert params["log_level"] == "info"
        assert params["output_dir"] == "/logs"

    def test_extract_common_params_custom(self):
        """Test extraction of common parameters with custom values."""
        custom_params = {
            "host": "example.com",
            "port": 8443,
            "cert_dir": "/custom/certs",
            "version": "draft29",
            "log_file": "/logs/test.log",
        }

        params = self.manager._extract_common_params(**custom_params)

        assert params["host"] == "example.com"
        assert params["port"] == 8443
        assert params["cert_dir"] == "/custom/certs"
        assert params["version"] == "draft29"
        assert params["log_file"] == "/logs/test.log"

    def test_get_supported_features(self):
        """Test getting supported features."""
        features = self.manager.get_supported_features()

        assert features["client"] is True
        assert features["server"] is True
        assert features["0rtt"] is True
        assert features["migration"] is True
        assert features["multipath"] is False
        assert features["qlog"] is True


def test_the_quic_base_leaves_the_run_command_to_each_manager():
    """Each QUIC manager renders its own run command; no QUIC base builds one.

    None of the three bases defines a run command builder or its argument and
    version helpers; get_supported_features, which each defines, is the
    positive control.
    """
    for base in (
        BaseQUICServiceManager,
        PythonQUICServiceManager,
        RustQUICServiceManager,
    ):
        members = vars(base)
        kept = [name for name in RUN_COMMAND_BUILDER if name in members]

        assert "get_supported_features" in members, base.__name__
        assert kept == [], base.__name__

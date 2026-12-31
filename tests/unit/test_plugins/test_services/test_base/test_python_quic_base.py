#!/usr/bin/env python3.10
"""Tests for PythonQUICServiceManager and BaseQUICServiceManager using real classes.

Tests the real implementations at:
- panther.plugins.services.base.quic_service_base.BaseQUICServiceManager
- panther.plugins.services.base.python_quic_base.PythonQUICServiceManager

All tests use real class behavior with IO boundaries mocked (filesystem,
Jinja2 template loading, logging).
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import MagicMock, Mock, patch

import pytest

from panther.config.core.models.service import (
    ImplementationConfig,
    ImplementationType,
    ProtocolConfig,
    ProtocolRole,
    ServiceConfig,
)
from panther.plugins.services.base.python_quic_base import PythonQUICServiceManager
from panther.plugins.services.base.quic_service_base import BaseQUICServiceManager

pytestmark = [pytest.mark.python_quic]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_service_config(
    name: str = "test_service",
    impl_name: str = "test_python_quic",
    impl_type: str = "iut",
    protocol_name: str = "quic",
    protocol_version: str = "rfc9000",
    role: str = "server",
    target: str | None = None,
) -> ServiceConfig:
    """Build a minimal ServiceConfig for testing."""
    proto_kwargs: Dict[str, Any] = {
        "name": protocol_name,
        "version": protocol_version,
        "role": role,
    }
    if role == "client":
        proto_kwargs["target"] = target or "server"

    return ServiceConfig(
        name=name,
        implementation=ImplementationConfig(name=impl_name, type=impl_type),
        protocol=ProtocolConfig(**proto_kwargs),
    )


def _make_protocol_config(
    name: str = "quic",
    version: str = "rfc9000",
    role: str = "server",
    target: str | None = None,
) -> ProtocolConfig:
    """Build a minimal ProtocolConfig for testing."""
    kwargs: Dict[str, Any] = {"name": name, "version": version, "role": role}
    if role == "client":
        kwargs["target"] = target or "server"
    return ProtocolConfig(**kwargs)


class ConcretePythonQUIC(PythonQUICServiceManager):
    """Concrete test implementation of PythonQUICServiceManager.

    Provides implementations for all abstract methods so that
    the real class can be instantiated in tests.
    """

    def _get_implementation_name(self) -> str:
        return "test_python_quic"

    def _get_python_module(self) -> str:
        return "test_quic_module"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        return []

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        return []

    def _do_prepare(self, plugin_manager=None):
        pass

    def handle_event(self, event):
        """Satisfy abstract method from IPlugin."""
        pass


@pytest.fixture
def service_config():
    """Minimal ServiceConfig for server role."""
    return _make_service_config(role="server")


@pytest.fixture
def client_service_config():
    """Minimal ServiceConfig for client role."""
    return _make_service_config(role="client", target="server")


@pytest.fixture
def protocol_config():
    """Minimal ProtocolConfig for quic/server."""
    return _make_protocol_config()


@pytest.fixture
def python_quic_manager(service_config, protocol_config):
    """Create a real ConcretePythonQUIC with IO mocked out.

    Mocks the filesystem checks and Jinja2 template loading that happen
    during IServiceManager.__init__, but leaves all QUIC/Python logic real.
    """
    with (
        patch("os.path.isdir", return_value=True),
        patch("os.listdir", return_value=[]),
        patch(
            "panther.plugins.services.services_interface.Environment",
            return_value=MagicMock(),
        ),
        patch(
            "panther.plugins.services.services_interface.FileSystemLoader",
            return_value=MagicMock(),
        ),
        patch(
            "panther.plugins.services.services_interface.select_autoescape",
            return_value=[],
        ),
    ):
        manager = ConcretePythonQUIC(
            service_config_to_test=service_config,
            service_type=ImplementationType.IUT,
            protocol=protocol_config,
            implementation_name="test_python_quic",
        )
    return manager


@pytest.fixture
def client_manager(client_service_config):
    """Create a ConcretePythonQUIC with client role."""
    protocol = _make_protocol_config(role="client", target="server")
    with (
        patch("os.path.isdir", return_value=True),
        patch("os.listdir", return_value=[]),
        patch(
            "panther.plugins.services.services_interface.Environment",
            return_value=MagicMock(),
        ),
        patch(
            "panther.plugins.services.services_interface.FileSystemLoader",
            return_value=MagicMock(),
        ),
        patch(
            "panther.plugins.services.services_interface.select_autoescape",
            return_value=[],
        ),
    ):
        manager = ConcretePythonQUIC(
            service_config_to_test=client_service_config,
            service_type=ImplementationType.IUT,
            protocol=protocol,
            implementation_name="test_python_quic",
        )
    return manager


# ===================================================================
# TestPythonQUICInheritance - class hierarchy and isinstance checks
# ===================================================================


class TestPythonQUICInheritance:
    """Verify class hierarchy relationships."""

    def test_is_instance_of_python_quic(self, python_quic_manager):
        assert isinstance(python_quic_manager, PythonQUICServiceManager)

    def test_is_instance_of_base_quic(self, python_quic_manager):
        assert isinstance(python_quic_manager, BaseQUICServiceManager)

    def test_protocol_name_set(self, python_quic_manager):
        assert python_quic_manager.protocol_name == "quic"

    def test_implementation_name_set(self, python_quic_manager):
        assert python_quic_manager.implementation_name == "test_python_quic"


# ===================================================================
# TestAbstractMethodImplementations
# ===================================================================


class TestAbstractMethodImplementations:
    """Test that abstract methods are implemented correctly."""

    def test_get_implementation_name(self, python_quic_manager):
        assert python_quic_manager._get_implementation_name() == "test_python_quic"

    def test_get_python_module(self, python_quic_manager):
        assert python_quic_manager._get_python_module() == "test_quic_module"

    def test_get_binary_name(self, python_quic_manager):
        """Real PythonQUICServiceManager._get_binary_name returns 'python -m <module>'."""
        assert python_quic_manager._get_binary_name() == "python -m test_quic_module"

    def test_get_binary_path_without_working_dir(self, python_quic_manager):
        """Without working_dir, _get_binary_path falls back to _get_binary_name."""
        python_quic_manager.working_dir = None
        assert python_quic_manager._get_binary_path() == "python -m test_quic_module"

    def test_get_binary_path_with_working_dir(self, python_quic_manager):
        """With working_dir set, _get_binary_path joins it with the binary name."""
        python_quic_manager.working_dir = "/opt/app"
        path = python_quic_manager._get_binary_path()
        assert path == "/opt/app/python -m test_quic_module"


# ===================================================================
# TestExtractCommonParams
# ===================================================================


class TestExtractCommonParams:
    """Test _extract_common_params method (real implementation)."""

    def test_defaults(self, python_quic_manager):
        params = python_quic_manager._extract_common_params()
        assert params["host"] == "localhost"
        assert params["port"] == 4443
        assert params["cert_dir"] == "/opt/certs"
        assert params["key_file"] == "/opt/certs/key.pem"
        assert params["cert_file"] == "/opt/certs/cert.pem"
        assert params["version"] == "rfc9000"
        assert params["log_level"] == "info"
        assert params["log_file"] is None
        assert params["output_dir"] == "/logs"

    def test_python_specific_defaults(self, python_quic_manager):
        """PythonQUICServiceManager adds python_path and asyncio_debug."""
        params = python_quic_manager._extract_common_params()
        assert params["python_path"] == "/opt/aioquic"
        assert params["asyncio_debug"] is False

    def test_custom_overrides(self, python_quic_manager):
        params = python_quic_manager._extract_common_params(
            host="example.com",
            port=8443,
            python_path="/custom/path",
            asyncio_debug=True,
        )
        assert params["host"] == "example.com"
        assert params["port"] == 8443
        assert params["python_path"] == "/custom/path"
        assert params["asyncio_debug"] is True

    def test_cert_dir_override(self, python_quic_manager):
        params = python_quic_manager._extract_common_params(
            cert_dir="/my/certs",
            cert_file="/my/certs/cert.pem",
            key_file="/my/certs/key.pem",
        )
        assert params["cert_dir"] == "/my/certs"
        assert params["cert_file"] == "/my/certs/cert.pem"
        assert params["key_file"] == "/my/certs/key.pem"


# ===================================================================
# TestBuildPythonEnvVars
# ===================================================================


class TestBuildPythonEnvVars:
    """Test _build_python_env_vars method (Python-specific)."""

    def test_default_env_vars(self, python_quic_manager):
        params = python_quic_manager._extract_common_params()
        env = python_quic_manager._build_python_env_vars(params)
        assert env["PYTHONPATH"] == "/opt/aioquic"
        assert env["PYTHONUNBUFFERED"] == "1"
        assert "PYTHONASYNCIODEBUG" not in env

    def test_asyncio_debug_enabled(self, python_quic_manager):
        params = python_quic_manager._extract_common_params(asyncio_debug=True)
        env = python_quic_manager._build_python_env_vars(params)
        assert env["PYTHONASYNCIODEBUG"] == "1"

    def test_custom_python_path(self, python_quic_manager):
        params = python_quic_manager._extract_common_params(python_path="/custom/lib")
        env = python_quic_manager._build_python_env_vars(params)
        assert env["PYTHONPATH"] == "/custom/lib"


# ===================================================================
# TestGetSupportedFeatures
# ===================================================================


class TestGetSupportedFeatures:
    """Test get_supported_features method."""

    def test_base_features(self, python_quic_manager):
        """Python QUIC inherits base QUIC features."""
        features = python_quic_manager.get_supported_features()
        assert features["client"] is True
        assert features["server"] is True
        assert features["0rtt"] is True
        assert features["qlog"] is True

    def test_python_specific_features(self, python_quic_manager):
        """Python QUIC adds async/python-specific features."""
        features = python_quic_manager.get_supported_features()
        assert features["async"] is True
        assert features["asyncio"] is True
        assert features["python"] is True
        assert features["interpreted"] is True

    def test_multipath_default_false(self, python_quic_manager):
        features = python_quic_manager.get_supported_features()
        assert features["multipath"] is False

    def test_migration_default_true(self, python_quic_manager):
        features = python_quic_manager.get_supported_features()
        assert features["migration"] is True


# ===================================================================
# TestIntegrationScenarios
# ===================================================================


class TestIntegrationScenarios:
    """End-to-end scenarios combining multiple real methods."""

    def test_features_include_both_base_and_python(self, python_quic_manager):
        """Supported features merge base QUIC and Python-specific flags."""
        features = python_quic_manager.get_supported_features()
        # Base QUIC
        assert features["client"] is True
        assert features["server"] is True
        assert features["0rtt"] is True
        assert features["qlog"] is True
        # Python-specific
        assert features["async"] is True
        assert features["asyncio"] is True
        assert features["python"] is True


# ===================================================================
# TestConstructorVariations
# ===================================================================


class TestConstructorVariations:
    """Test different constructor parameter combinations."""

    def _make_manager(self, **kwargs):
        """Helper to construct a ConcretePythonQUIC with IO mocked."""
        svc = kwargs.pop(
            "service_config",
            _make_service_config(role="server"),
        )
        proto = kwargs.pop(
            "protocol",
            _make_protocol_config(role="server"),
        )
        stype = kwargs.pop("service_type", ImplementationType.IUT)
        impl = kwargs.pop("implementation_name", "test_python_quic")
        with (
            patch("os.path.isdir", return_value=True),
            patch("os.listdir", return_value=[]),
            patch(
                "panther.plugins.services.services_interface.Environment",
                return_value=MagicMock(),
            ),
            patch(
                "panther.plugins.services.services_interface.FileSystemLoader",
                return_value=MagicMock(),
            ),
            patch(
                "panther.plugins.services.services_interface.select_autoescape",
                return_value=[],
            ),
        ):
            return ConcretePythonQUIC(
                service_config_to_test=svc,
                service_type=stype,
                protocol=proto,
                implementation_name=impl,
                **kwargs,
            )

    def test_with_string_service_type(self):
        """Accept string 'iut' for service_type."""
        mgr = self._make_manager(service_type="iut")
        assert mgr.service_type_normalized == "IUT"

    def test_with_testers_service_type(self):
        """Accept 'testers' for service_type."""
        mgr = self._make_manager(service_type="testers")
        assert mgr.service_type_normalized == "TESTERS"

    def test_with_event_manager(self):
        """Accept an event_manager parameter."""
        mock_em = Mock()
        mgr = self._make_manager(event_manager=mock_em)
        assert mgr.event_manager is mock_em

    def test_with_global_config(self):
        """Accept a global_config parameter."""
        mock_gc = Mock()
        mgr = self._make_manager(global_config=mock_gc)
        assert mgr.global_config is mock_gc

    def test_invalid_service_type_raises(self):
        """Invalid service_type string raises ValueError."""
        with pytest.raises(ValueError, match="Invalid service type"):
            self._make_manager(service_type="invalid_type")

    def test_client_role_config(self):
        """Construct with client-role configs."""
        svc = _make_service_config(role="client", target="server")
        proto = _make_protocol_config(role="client", target="server")
        mgr = self._make_manager(
            service_config=svc,
            protocol=proto,
        )
        assert mgr.role == ProtocolRole.CLIENT


# ===================================================================
# TestIsTester
# ===================================================================


class TestIsTester:
    """Test is_tester method inherited from IImplementationManager."""

    def test_is_not_tester(self, python_quic_manager):
        """IUT implementations return False for is_tester."""
        assert python_quic_manager.is_tester() is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

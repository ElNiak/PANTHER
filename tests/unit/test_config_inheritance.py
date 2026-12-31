#!/usr/bin/env python3
"""Test configuration inheritance hierarchy after fixes."""
import pytest
from pydantic import ValidationError

from panther.config.core.models.environment import (
    ExecutionEnvironmentConfig,
    NetworkEnvironmentConfig,
)
from panther.config.core.models.service import ServiceConfig
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)
from panther.plugins.services.iut.quic.picoquic.config_schema import PicoquicConfig

SERVICE_PREFIX_SENTINEL = "zz-sentinel"


class TestConfigInheritance:
    """Test that all plugin configs properly inherit from base plugin config classes."""

    def test_network_environment_configs_inherit_correctly(self):
        """Test network environment configs inherit from NetworkEnvironmentConfig."""
        # Docker Compose
        dc_config = DockerComposeConfig()
        assert isinstance(dc_config, NetworkEnvironmentConfig)
        assert dc_config.type == "docker_compose"
        assert hasattr(dc_config, "enabled")  # From base config
        assert hasattr(dc_config, "network_name")  # From NetworkEnvironmentConfig

        # Localhost Single Container (now fixed)
        lsc_config = LocalhostSingleContainerConfig()
        assert isinstance(lsc_config, NetworkEnvironmentConfig)
        assert lsc_config.type == "localhost_single_container"
        assert hasattr(lsc_config, "enabled")
        assert hasattr(lsc_config, "network_name")

        # Shadow NS (now fixed)
        sns_config = ShadowNSConfig()
        assert isinstance(sns_config, NetworkEnvironmentConfig)
        assert sns_config.type == "shadow_ns"
        assert hasattr(sns_config, "enabled")
        assert hasattr(sns_config, "network_name")

    def test_execution_environment_configs_inherit_correctly(self):
        """Test execution environment configs inherit from ExecutionEnvironmentConfig."""
        strace_config = StraceConfig()
        assert isinstance(strace_config, ExecutionEnvironmentConfig)
        assert hasattr(strace_config, "enabled")  # From base config
        assert hasattr(
            strace_config, "output_format"
        )  # From ExecutionEnvironmentConfig

    def test_service_configs_inherit_correctly(self):
        """Test service configs inherit from ServiceConfig."""
        picoquic_config = PicoquicConfig()
        assert isinstance(picoquic_config, ServiceConfig)
        assert hasattr(picoquic_config, "docker_image")  # From ServiceConfig
        assert hasattr(picoquic_config, "build_from_source")

    def test_config_fields_are_pydantic_validated(self):
        """Test that configs use Pydantic validation."""
        # Test field validation
        with pytest.raises(ValidationError):
            # Invalid type for network_name
            LocalhostSingleContainerConfig(network_name=123)

        # Test default values work
        config = LocalhostSingleContainerConfig()
        assert config.network_name is None  # From base class default
        assert config.version == "3.8"  # From specific class default

    def test_shadow_ns_nested_configs(self):
        """Test Shadow NS nested config structure."""
        config = ShadowNSConfig()

        # Check nested configs exist and have proper defaults
        assert config.general.stop_time == "300s"
        assert config.experimental.strace_logging_mode == "standard"
        assert config.network.latency == 10
        assert config.hosts.server.ip_addr == "11.0.0.1"
        assert config.hosts.client.ip_addr == "11.0.0.2"

    def test_config_serialization(self):
        """Localhost serializes its declared fields to a dict.

        It declares monitoring_interval_seconds and no service_prefix field, and
        no declared field takes a service_prefix value under an alias. Built
        from declared fields alone it holds no extra key; it keeps any extra key
        it is given.
        """
        # The model accepts extra keys, so a serialized value alone cannot tell a
        # declared field from an extra key: check the declared fields directly.
        fields = LocalhostSingleContainerConfig.model_fields
        assert "monitoring_interval_seconds" in fields
        assert "service_prefix" not in fields
        assert _service_prefix_reading(LocalhostSingleContainerConfig) == (
            SERVICE_PREFIX_SENTINEL,
            [],
        )

        config = LocalhostSingleContainerConfig(
            environment={"TEST_VAR": "test_value"}, monitoring_interval_seconds=7
        )
        assert config.model_extra == {}

        config_dict = config.dict()
        assert config_dict["type"] == "localhost_single_container"
        assert config_dict["environment"] == {"TEST_VAR": "test_value"}
        assert config_dict["monitoring_interval_seconds"] == 7
        assert "enabled" in config_dict  # From base class

    def test_docker_compose_config_declares_no_service_prefix(self):
        """Docker Compose declares no service_prefix field."""
        # The model accepts extra keys, so a YAML service_prefix still loads
        # as an extra key: check the declared fields, and that no declared field
        # takes the value under an alias.
        assert "service_prefix" not in DockerComposeConfig.model_fields
        assert _service_prefix_reading(DockerComposeConfig) == (
            SERVICE_PREFIX_SENTINEL,
            [],
        )


def _service_prefix_reading(config_class):
    """Load a sentinel service_prefix; say where its value lands.

    A declared field that takes service_prefix under an alias consumes the key,
    so the key is no extra key, even when the field stores the value converted
    (a path, an upper-cased string, a list). With no such field the key stays an
    extra key with its value unchanged.

    Returns:
        The value the model's extra keys hold under service_prefix (None when
        a field consumed the key), and the declared fields holding the value
        unchanged.
    """
    config = config_class(service_prefix=SERVICE_PREFIX_SENTINEL)
    holding = [
        name
        for name in type(config).model_fields
        if getattr(config, name) == SERVICE_PREFIX_SENTINEL
    ]
    return config.model_extra.get("service_prefix"), holding


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

"""Comprehensive unit tests for GperfHeapEnvironment.

Tests memory heap profiling functionality, configuration handling, and command generation.
"""

import logging
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.service import ImplementationConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gperf_heap.config_schema import (
    GperfHeapConfig,
)
from panther.plugins.environments.execution_environment.gperf_heap.gperf_heap import (
    GperfHeapEnvironment,
)


class TestGperfHeapEnvironmentInitialization:
    """Test suite for GperfHeapEnvironment initialization."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_basic_initialization(self, mock_std_init, temp_output_dir, event_manager):
        """Test basic GperfHeapEnvironment initialization."""
        config = GperfHeapConfig()

        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        assert env.env_config_to_test == config
        assert env.output_dir == temp_output_dir
        assert env.env_type == "execution"
        assert env.env_sub_type == "gperf_heap"
        assert env.event_manager == event_manager

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_plugin_registration_decorator(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test that plugin is properly decorated with registration info."""
        # Check if the plugin decorator was applied
        assert hasattr(GperfHeapEnvironment, "_PLUGIN_MANIFEST")

        manifest = GperfHeapEnvironment._PLUGIN_MANIFEST
        assert manifest.name == "gperf_heap"
        assert manifest.version == "1.0.0"
        assert (
            manifest.description
            == "Memory heap profiling execution environment using Google Performance Tools"
        )
        assert "heap_profiling" in manifest.capabilities
        assert "memory_analysis" in manifest.capabilities
        assert "leak_detection" in manifest.capabilities
        assert "gperf" in manifest.external_dependencies

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_inheritance_chain(self, mock_std_init, temp_output_dir, event_manager):
        """Test that GperfHeapEnvironment has correct inheritance."""
        from panther.plugins.environments.execution_environment.base_execution_environment import (
            BaseExecutionEnvironment,
        )

        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        assert isinstance(env, BaseExecutionEnvironment)
        assert isinstance(env, GperfHeapEnvironment)


class TestGperfHeapEnvironmentVariableGeneration:
    """Test suite for environment variable generation."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_heap_environment_vars_basic(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test basic environment variable generation."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        env_vars = env._build_heap_environment_vars("/tmp/heap.prof")

        # Check required environment variables
        assert "HEAPPROFILE" in env_vars
        assert env_vars["HEAPPROFILE"] == "/tmp/heap.prof"
        assert "LD_PRELOAD" in env_vars
        assert "libtcmalloc_and_profiler.so.4" in env_vars["LD_PRELOAD"]

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_heap_environment_vars_with_allocation_interval(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test environment variable generation with allocation interval."""
        config = GperfHeapConfig(heap_profile_allocation_interval=2048)

        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        env_vars = env._build_heap_environment_vars("/tmp/heap.prof")

        assert "HEAP_PROFILE_ALLOCATION_INTERVAL" in env_vars
        assert env_vars["HEAP_PROFILE_ALLOCATION_INTERVAL"] == "2048"

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_heap_environment_vars_with_heap_check(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test environment variable generation with heap check type."""
        config = GperfHeapConfig(heap_check_type="strict")

        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        env_vars = env._build_heap_environment_vars("/tmp/heap.prof")

        assert "HEAPCHECK" in env_vars
        assert env_vars["HEAPCHECK"] == "strict"

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_heap_environment_vars_typed_config(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test environment variable generation with typed config values."""
        config = GperfHeapConfig(
            heap_profile_allocation_interval=4096,
            heap_check_type="normal",
        )

        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        env_vars = env._build_heap_environment_vars("/tmp/heap.prof")

        assert "HEAP_PROFILE_ALLOCATION_INTERVAL" in env_vars
        assert env_vars["HEAP_PROFILE_ALLOCATION_INTERVAL"] == "4096"
        assert "HEAPCHECK" in env_vars
        assert env_vars["HEAPCHECK"] == "normal"


class TestGperfHeapPostProcessingCommand:
    """Test suite for post-processing command generation."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_post_processing_command_basic(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test basic post-processing command generation."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        command = env._build_post_processing_command(
            "/tmp/heap.prof", "/tmp/heap_analysis.txt", "test_service"
        )

        # Check command contains expected elements
        assert "GPerf Heap Analysis" in command
        assert "/tmp/heap.prof" in command
        assert "/tmp/heap_analysis.txt" in command
        assert "test_service" in command
        assert "report=$(google-pprof --text --lines " in command
        assert "--tree" not in command
        assert "Top Memory Consumers" in command
        assert "Memory Allocation Tree" not in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_post_processing_command_custom_pprof(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test post-processing command with custom pprof binary."""
        config = GperfHeapConfig(pprof_binary="/custom/bin/pprof")

        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        command = env._build_post_processing_command(
            "/tmp/heap.prof", "/tmp/heap_analysis.txt", "test_service"
        )

        # Should use custom pprof binary
        assert "report=$(/custom/bin/pprof --text --lines " in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_post_processing_command_typed_config(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test post-processing command with typed config pprof binary."""
        config = GperfHeapConfig(pprof_binary="/typed/bin/pprof")
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        command = env._build_post_processing_command(
            "/tmp/heap.prof", "/tmp/heap_analysis.txt", "test_service"
        )

        # Should use typed config pprof binary
        assert "report=$(/typed/bin/pprof --text --lines " in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_post_processing_command_default_pprof(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test post-processing command with default pprof binary."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        command = env._build_post_processing_command(
            "/tmp/heap.prof", "/tmp/heap_analysis.txt", "test_service"
        )

        # Should use the name the profile image installs pprof under
        assert "report=$(google-pprof --text --lines " in command
        assert "/typed/bin/pprof" not in command


class TestGperfHeapCommandGeneration:
    """Test suite for command generation functionality."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_basic(self, mock_std_init, temp_output_dir, event_manager):
        """Test basic command generation."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        command = env.to_command(output_file="/tmp/test_heap.prof")

        expected_parts = [
            "env",
            "HEAPPROFILE=/tmp/test_heap.prof",
            "LD_PRELOAD=",
            "libtcmalloc_and_profiler.so.4",
        ]

        for part in expected_parts:
            assert part in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_default_output_file(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test command generation with default output file."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should use default output file
        assert "HEAPPROFILE=/tmp/heap_profile" in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_with_all_env_vars(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test command generation with all environment variables."""
        config = GperfHeapConfig(
            heap_profile_allocation_interval=1024,
            heap_check_type="strict",
        )

        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should include all configured environment variables
        assert "HEAPPROFILE=" in command
        assert "LD_PRELOAD=" in command
        assert "HEAP_PROFILE_ALLOCATION_INTERVAL=1024" in command
        assert "HEAPCHECK=strict" in command


class TestGperfHeapPluginSpecificSetup:
    """Test suite for plugin-specific environment setup."""

    def create_mock_service(self, gperf_compatible=True, service_name="test_service"):
        """Helper to create mock service."""
        service = Mock()
        service.service_config_to_test.implementation.gperf_compatible = (
            gperf_compatible
        )
        service.service_name = service_name
        return service

    @patch(
        "panther.plugins.environments.execution_environment.gperf_heap.gperf_heap.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_plugin_specific_environment_single_service(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with single gperf-compatible service."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.side_effect = [
            "/tmp/heap.prof",
            "/tmp/heap_analysis.txt",
            "/tmp/heap_profile.pdf",
        ]
        mock_cmd_builder.service_name = "test_service"
        mock_cmd_builder.build_and_apply.return_value = ["command1", "command2"]
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        env._setup_plugin_specific_environment([service], "test_timestamp")

        # Verify builder was created correctly
        mock_builder.assert_called_once_with(
            service=service,
            environment_name="gperf_heap",
            timestamp="test_timestamp",
            register_output_callback=env.register_output_file,
            logger=env.logger,
        )

        # Verify output files were registered
        assert mock_cmd_builder.register_output_file.call_count == 3

        # Verify first call for heap profile
        first_call = mock_cmd_builder.register_output_file.call_args_list[0]
        assert first_call[1]["file_type"] == "heap_profile"
        assert first_call[1]["extension"] == "prof"

        # Verify second call for heap analysis
        second_call = mock_cmd_builder.register_output_file.call_args_list[1]
        assert second_call[1]["file_type"] == "heap_analysis"
        assert second_call[1]["extension"] == "txt"

        # Verify third call for the PDF, which generate_pdf adds by default
        third_call = mock_cmd_builder.register_output_file.call_args_list[2]
        assert third_call[1]["file_type"] == "heap_profile_pdf"
        assert third_call[1]["extension"] == "pdf"

        # Verify wrapper command was added
        mock_cmd_builder.add_wrapper_command.assert_called_once()

        # Verify the analysis and the PDF post-processing steps were added
        assert mock_cmd_builder.add_post_processing.call_count == 2

        # Verify build_and_apply was called
        mock_cmd_builder.build_and_apply.assert_called_once_with(
            env.modify_service_commands
        )

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_plugin_specific_environment_incompatible_service(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test setup skips incompatible services."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        # Create incompatible service
        service = self.create_mock_service(gperf_compatible=False)

        mock_logger = MagicMock()
        env._logger = mock_logger

        with patch(
            "panther.plugins.environments.execution_environment.gperf_heap.gperf_heap.create_execution_environment_builder"
        ) as mock_builder:
            env._setup_plugin_specific_environment([service], "test_timestamp")

            # Should not create builder for incompatible service
            mock_builder.assert_not_called()

            # Should log skip message
            mock_logger.debug.assert_called_with(
                "Skipping gperf heap profiling for %s (not gperf compatible)",
                "test_service",
            )

    @patch(
        "panther.plugins.environments.execution_environment.gperf_heap.gperf_heap.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_multiple_services_mixed_compatibility(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with multiple services (compatible and incompatible)."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        # Create multiple services
        service1 = self.create_mock_service(
            gperf_compatible=True, service_name="service1"
        )
        service2 = self.create_mock_service(
            gperf_compatible=False, service_name="service2"
        )
        service3 = self.create_mock_service(
            gperf_compatible=True, service_name="service3"
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.side_effect = [
            "/tmp/heap.prof",
            "/tmp/heap_analysis.txt",
            "/tmp/heap_profile.pdf",  # First service
            "/tmp/heap2.prof",
            "/tmp/heap2_analysis.txt",
            "/tmp/heap2_profile.pdf",  # Third service
        ]
        mock_builder.return_value = mock_cmd_builder

        services = [service1, service2, service3]

        env._setup_plugin_specific_environment(services, "test_timestamp")

        # Should create builder for 2 compatible services (service1 and service3)
        assert mock_builder.call_count == 2

    @patch(
        "panther.plugins.environments.execution_environment.gperf_heap.gperf_heap.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_empty_services_list(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with empty services list."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        env._setup_plugin_specific_environment([], "test_timestamp")

        # Should not create any builders
        mock_builder.assert_not_called()


class TestGperfHeapEnvironmentUpdates:
    """Test suite for environment update functionality."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_update_environment(self, mock_std_init, temp_output_dir, event_manager):
        """Test environment update functionality."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        mock_logger = MagicMock()
        env._logger = mock_logger

        env.update_environment(
            execution_environment=Mock(),
            global_config=GlobalConfig(),
            plugin_manager=Mock(),
            services_managers=[],
            test_config=Mock(),
        )

        # Should log debug message
        mock_logger.debug.assert_called_once_with(
            "Updated environment for gperf heap profiling execution"
        )


class TestGperfHeapErrorHandling:
    """Test suite for error handling and edge cases."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_service_without_service_name_attribute(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test handling service without service_name attribute."""
        config = GperfHeapConfig()
        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        # Create service without service_name attribute
        service = Mock()
        service.service_config_to_test.implementation.gperf_compatible = False
        del service.service_name  # Remove service_name attribute
        service.__class__.__name__ = "TestHeapServiceManager"

        mock_logger = MagicMock()
        env._logger = mock_logger

        env._setup_plugin_specific_environment([service], "test_timestamp")

        # Should use class name as fallback
        mock_logger.debug.assert_called_with(
            "Skipping gperf heap profiling for %s (not gperf compatible)",
            "TestHeapServiceManager",
        )

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_config_with_none_values(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test configuration with None values."""
        config = GperfHeapConfig(
            tcmalloc_library=None, heap_profile_allocation_interval=None
        )

        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should handle None values gracefully
        assert "HEAPPROFILE=" in command
        assert "LD_PRELOAD=" in command
        # Should not include None interval
        assert "HEAP_PROFILE_ALLOCATION_INTERVAL=" not in command


class TestGperfHeapIntegration:
    """Integration-like tests within unit test scope."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_full_workflow_simulation(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test a full workflow simulation."""
        config = GperfHeapConfig(
            heap_profile_allocation_interval=2048,
            heap_check_type="normal",
            generate_pdf=True,
            enable_leak_check=True,
        )

        env = GperfHeapEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_heap",
            event_manager=event_manager,
        )

        # Test environment variable generation
        env_vars = env._build_heap_environment_vars("/tmp/test_heap.prof")

        assert env_vars["HEAPPROFILE"] == "/tmp/test_heap.prof"
        assert "libtcmalloc_and_profiler.so.4" in env_vars["LD_PRELOAD"]
        assert env_vars["HEAP_PROFILE_ALLOCATION_INTERVAL"] == "2048"
        assert env_vars["HEAPCHECK"] == "normal"

        # Test command generation
        command = env.to_command(output_file="/tmp/test.prof")

        assert "env" in command
        assert "HEAPPROFILE=/tmp/test.prof" in command
        assert "HEAP_PROFILE_ALLOCATION_INTERVAL=2048" in command
        assert "HEAPCHECK=normal" in command

        # Test post-processing command generation
        post_cmd = env._build_post_processing_command(
            "/tmp/heap.prof", "/tmp/analysis.txt", "test_service"
        )

        assert "GPerf Heap Analysis" in post_cmd
        assert "Top Memory Consumers" in post_cmd

        # Test environment update
        env.update_environment(
            execution_environment=Mock(),
            global_config=GlobalConfig(),
            plugin_manager=Mock(),
            services_managers=[],
            test_config=Mock(),
        )

        # Should complete without errors
        assert True


PROFILE_PREFIX = "/app/logs/server_heap_profile_ts1.prof"
ANALYSIS_FILE = "/app/logs/server_heap_analysis_ts1.txt"


def _service_with(implementation):
    """Return a service manager whose implementation is the given config."""
    return SimpleNamespace(
        service_name="server",
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=implementation),
    )


def _set_up(tmp_path, service, config=None):
    """Set gperf_heap up for one service with the real command builder."""
    env = GperfHeapEnvironment(
        config or GperfHeapConfig(),
        str(tmp_path),
        "execution_environment",
        "gperf_heap",
        EventManager(),
    )
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="ts1",
        plugin_manager=MagicMock(),
    )
    return env


def _wrapper_writes(service):
    return [
        command
        for command in service.run_cmd["pre_run_cmds"]
        if "cat > /app/logs/server_exec_env_wrappers.txt" in command
    ]


class TestGperfHeapProfilesByDefault:
    """An implementation profiles unless it sets gperf_compatible to false."""

    def test_an_implementation_that_does_not_set_the_field_is_profiled(self, tmp_path):
        service = _service_with(ImplementationConfig(name="picoquic", type="iut"))

        env = _set_up(tmp_path, service)

        writes = _wrapper_writes(service)
        assert len(writes) == 1
        assert f'\n{env.to_command(output_file=PROFILE_PREFIX)} "$@"\nEOF\n' in (
            writes[0]
        )

    def test_gperf_compatible_false_still_skips_the_service(self, tmp_path):
        service = _service_with(
            ImplementationConfig(name="picoquic", type="iut", gperf_compatible=False)
        )

        _set_up(tmp_path, service)

        assert service.run_cmd == {"pre_run_cmds": [], "post_run_cmds": []}
        assert service.environments == {}


#: The memory map of a dump: the program's read-only mapping, an anonymous one and
#: [vdso] come before the program's executable mapping, a library's after it.
MAP = """
MAPPED_LIBRARIES:
55d0c0a00000-55d0c0a01000 r--p 00000000 08:01 1234                       {program}
7f0000000000-7f0000001000 r-xp 00000000 00:00 0
7ffd00000000-7ffd00002000 r-xp 00000000 00:00 0                          [vdso]
55d0c0a01000-55d0c0a02000 r-xp 00001000 08:01 1234                       {program}
7f1200000000-7f1200178000 r-xp 00022000 08:01 99      /usr/lib/libc-2.31.so
"""


class TestGperfHeapAnalysisAfterTheRun:
    """The heap analysis runs after the service, on gperftools' numbered dumps."""

    def _post_run(self, tmp_path, **fields):
        service = _service_with(SimpleNamespace())
        _set_up(tmp_path, service, GperfHeapConfig(**fields))
        assert not any(
            "GPerf Heap Analysis" in command
            for command in service.run_cmd["pre_run_cmds"]
        )
        [command] = [
            command
            for command in service.run_cmd["post_run_cmds"]
            if command.startswith("# GPerf heap analysis for server\n")
        ]
        return command

    def test_pprof_binary_is_a_declared_field(self):
        assert GperfHeapConfig.model_fields["pprof_binary"].default == "google-pprof"

    def test_the_analysis_waits_for_the_first_numbered_dump(self, tmp_path):
        command = self._post_run(tmp_path)

        assert f'if [ -f "{PROFILE_PREFIX}.0001.heap" ]; then' in command
        assert f'echo "=== GPerf Heap Analysis ===" > {ANALYSIS_FILE}' in command
        subprocess.run(["bash", "-n", "-c", command], check=True)

    def test_the_analysis_reads_the_latest_dump_with_pprof(self, tmp_path):
        logs = tmp_path / "logs"
        logs.mkdir()
        pprof = tmp_path / "pprof"
        pprof.write_text('#!/bin/sh\necho "stand-in pprof $*"\n')
        pprof.chmod(0o755)
        for number in ("0001", "0002"):
            (logs / f"server_heap_profile_ts1.prof.{number}.heap").write_text("")
        command = self._post_run(tmp_path, pprof_binary=str(pprof))

        subprocess.run(
            ["bash", "-c", command.replace("/app/logs", str(logs))],
            check=True,
            capture_output=True,
        )

        latest = logs / "server_heap_profile_ts1.prof.0002.heap"
        analysis = (logs / "server_heap_analysis_ts1.txt").read_text()
        assert f"Analyzing profile: {latest}" in analysis
        assert f"stand-in pprof --text --lines {latest}" in analysis
        setup_log = (logs / "server_exec_env_setup.log").read_text()
        assert (
            f"Generated GPerf heap analysis: {logs}/server_heap_analysis_ts1.txt"
            in setup_log
        )

    @pytest.mark.parametrize(
        "program",
        ["/usr/local/bin/picoquicdemo", "/opt/my server/bin/picoquic demo"],
        ids=["plain", "with_spaces"],
    )
    def test_google_pprof_gets_the_program_the_dump_names(self, tmp_path, program):
        logs = tmp_path / "logs"
        logs.mkdir()
        tools = tmp_path / "tools"
        tools.mkdir()
        pprof = tools / "google-pprof"
        pprof.write_text('#!/bin/sh\necho "$# arguments"\nprintf "<%s>\\n" "$@"\n')
        pprof.chmod(0o755)
        dump = logs / "server_heap_profile_ts1.prof.0001.heap"
        dump.write_text("heap profile: 1: 8 [1: 8] @ heapprofile\n")
        with dump.open("a") as stream:
            stream.write(MAP.format(program=program))
        command = self._post_run(tmp_path)

        subprocess.run(
            ["bash", "-c", command.replace("/app/logs", str(logs))],
            check=True,
            capture_output=True,
            env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
        )

        analysis = (logs / "server_heap_analysis_ts1.txt").read_text()
        report = analysis.split("=== Top Memory Consumers ===\n", 1)[1]
        assert report.splitlines() == [
            "4 arguments",
            "<--text>",
            "<--lines>",
            f"<{program}>",
            f"<{dump}>",
        ]

    def test_the_analysis_skips_a_child_process_dump(self, tmp_path):
        # A forked child writes <prefix>_<pid>.NNNN.heap, which a version sort
        # places after the main process's numbered dumps.
        logs = tmp_path / "logs"
        logs.mkdir()
        pprof = tmp_path / "pprof"
        pprof.write_text('#!/bin/sh\necho "stand-in pprof $*"\n')
        pprof.chmod(0o755)
        for number in ("0001", "0002", "0003"):
            (logs / f"server_heap_profile_ts1.prof.{number}.heap").write_text("")
        (logs / "server_heap_profile_ts1.prof_4242.0001.heap").write_text("")
        command = self._post_run(tmp_path, pprof_binary=str(pprof))

        subprocess.run(
            ["bash", "-c", command.replace("/app/logs", str(logs))],
            check=True,
            capture_output=True,
        )

        latest = logs / "server_heap_profile_ts1.prof.0003.heap"
        analysis = (logs / "server_heap_analysis_ts1.txt").read_text()
        assert f"Analyzing profile: {latest}" in analysis
        assert f"stand-in pprof --text --lines {latest}" in analysis
        assert "_4242" not in analysis

    def _analysis_with(self, tmp_path, pprof_script=None):
        """Run the post-run step on one numbered dump; return the analysis text."""
        logs = tmp_path / "logs"
        logs.mkdir()
        pprof = tmp_path / "pprof"
        if pprof_script is not None:
            pprof.write_text(pprof_script)
            pprof.chmod(0o755)
        (logs / "server_heap_profile_ts1.prof.0001.heap").write_text("")
        command = self._post_run(tmp_path, pprof_binary=str(pprof))

        subprocess.run(
            ["bash", "-c", command.replace("/app/logs", str(logs))],
            check=True,
            capture_output=True,
        )

        return (logs / "server_heap_analysis_ts1.txt").read_text()

    @pytest.mark.parametrize(
        ("pprof_script", "status"),
        [(None, 127), ('#!/bin/sh\necho "pprof: bad profile" >&2\nexit 1\n', 1)],
        ids=["missing", "failing"],
    )
    def test_a_pprof_that_cannot_run_is_reported_in_the_analysis(
        self, tmp_path, pprof_script, status
    ):
        analysis = self._analysis_with(tmp_path, pprof_script)

        assert f"Failed to generate text report (pprof exit status {status})" in (
            analysis
        )

    def test_a_successful_report_holds_only_what_pprof_writes_to_stdout(self, tmp_path):
        analysis = self._analysis_with(
            tmp_path,
            '#!/bin/sh\necho "Using local file profile." >&2\n'
            'echo "Total: 5.0 MB"\n',
        )

        assert analysis.count("Total: 5.0 MB") == 1
        assert "Using local file" not in analysis
        assert "Failed to generate" not in analysis

    def test_without_a_dump_the_analysis_is_skipped(self, tmp_path):
        logs = tmp_path / "logs"
        logs.mkdir()
        command = self._post_run(tmp_path)

        subprocess.run(
            ["bash", "-c", command.replace("/app/logs", str(logs))],
            check=True,
            capture_output=True,
        )

        assert not (logs / "server_heap_analysis_ts1.txt").exists()
        assert (logs / "server_exec_env_setup.log").read_text() == (
            f"Input file not found: {logs}/server_heap_profile_ts1.prof.0001.heap\n"
        )


DEFAULT_PRELOAD = (
    "LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libtcmalloc_and_profiler.so.4:$LD_PRELOAD"
)
DEFAULT_INTERVAL = "HEAP_PROFILE_TIME_INTERVAL=10"
LEAK_REPORT_PPROF = "PPROF_PATH=/usr/bin/google-pprof"


class TestGperfHeapFieldsReachTheWrapper:
    """Each heap field becomes its gperftools variable in the service's wrapper."""

    def _wrapper(self, tmp_path, **fields):
        service = _service_with(SimpleNamespace())
        env = _set_up(tmp_path, service, GperfHeapConfig(**fields))
        [write] = _wrapper_writes(service)
        wrapper = write.split("<< 'EOF'\n", 1)[1].split("\nEOF\n", 1)[0]
        assert wrapper == env.to_command(output_file=PROFILE_PREFIX) + ' "$@"'
        return wrapper

    def test_the_default_wrapper_sets_the_profile_the_preload_and_the_interval(
        self, tmp_path
    ):
        assert self._wrapper(tmp_path) == (
            f"env HEAPPROFILE={PROFILE_PREFIX} {DEFAULT_PRELOAD} "
            f'{DEFAULT_INTERVAL} "$@"'
        )

    @pytest.mark.parametrize("interval", [None, 0])
    def test_a_null_or_zero_time_interval_sets_none(self, tmp_path, interval):
        assert self._wrapper(tmp_path, heap_profile_time_interval=interval) == (
            f'env HEAPPROFILE={PROFILE_PREFIX} {DEFAULT_PRELOAD} "$@"'
        )

    def test_tcmalloc_library_is_the_preloaded_library(self, tmp_path):
        wrapper = self._wrapper(tmp_path, tcmalloc_library="/opt/lib/libtcmalloc.so.4")

        assert wrapper == (
            f"env HEAPPROFILE={PROFILE_PREFIX} "
            "LD_PRELOAD=/opt/lib/libtcmalloc.so.4:$LD_PRELOAD "
            f'{DEFAULT_INTERVAL} "$@"'
        )

    def test_the_inuse_and_time_intervals_are_passed(self, tmp_path):
        wrapper = self._wrapper(
            tmp_path,
            heap_profile_inuse_interval="1048576",
            heap_profile_time_interval=30,
        )

        assert wrapper == (
            f"env HEAPPROFILE={PROFILE_PREFIX} {DEFAULT_PRELOAD} "
            'HEAP_PROFILE_INUSE_INTERVAL=1048576 HEAP_PROFILE_TIME_INTERVAL=30 "$@"'
        )

    @pytest.mark.parametrize(
        "fields, heapcheck",
        [
            ({"enable_leak_check": True}, "normal"),
            ({"enable_leak_check": True, "leak_check_at_exit": False}, "local"),
            ({"enable_leak_check": True, "heap_check_type": "strict"}, "strict"),
            (
                {
                    "enable_leak_check": True,
                    "leak_check_at_exit": False,
                    "heap_check_type": "draconian",
                },
                "draconian",
            ),
            ({"heap_check_type": "strict"}, "strict"),
        ],
    )
    def test_the_leak_check_sets_heapcheck_and_an_explicit_type_wins(
        self, tmp_path, fields, heapcheck
    ):
        wrapper = self._wrapper(tmp_path, **fields)

        # PPROF_PATH lets the leak report name each frame.
        assert wrapper == (
            f"env HEAPPROFILE={PROFILE_PREFIX} {DEFAULT_PRELOAD} "
            f'{DEFAULT_INTERVAL} HEAPCHECK={heapcheck} {LEAK_REPORT_PPROF} "$@"'
        )

    def test_leak_check_at_exit_alone_sets_no_heapcheck(self, tmp_path):
        wrapper = self._wrapper(tmp_path, leak_check_at_exit=False)

        assert "HEAPCHECK" not in wrapper
        assert "PPROF_PATH" not in wrapper

    def test_the_leak_report_runs_google_pprof_whatever_pprof_binary_names(
        self, tmp_path
    ):
        wrapper = self._wrapper(
            tmp_path, enable_leak_check=True, pprof_binary="/opt/bin/pprof"
        )

        assert f" HEAPCHECK=normal {LEAK_REPORT_PPROF} " in wrapper
        assert "/opt/bin/pprof" not in wrapper

    def test_the_mmap_options_are_passed(self, tmp_path):
        wrapper = self._wrapper(tmp_path, profile_mmap=True, only_mmap_profile=True)

        assert wrapper == (
            f"env HEAPPROFILE={PROFILE_PREFIX} {DEFAULT_PRELOAD} "
            f"{DEFAULT_INTERVAL} "
            'HEAP_PROFILE_MMAP=true HEAP_PROFILE_ONLY_MMAP=true "$@"'
        )


class TestGperfHeapWarnsOfTheLeakCheck:
    """A leak check warns once for each service it wraps, at setup."""

    def _warnings(self, tmp_path, caplog, **fields):
        """Set an IUT up, then a tester, as docker_compose does: one at a time."""
        iut = SimpleNamespace(
            service_name="picoquic_server",
            role=ProtocolRole.SERVER,
            run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
            environments={},
            service_config_to_test=SimpleNamespace(
                implementation=ImplementationConfig(name="picoquic", type="iut")
            ),
        )
        tester = SimpleNamespace(
            service_name="ivy_client",
            role=ProtocolRole.CLIENT,
            run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
            environments={},
            service_config_to_test=SimpleNamespace(
                implementation=ImplementationConfig(name="panther_ivy", type="testers")
            ),
        )
        env = GperfHeapEnvironment(
            GperfHeapConfig(**fields),
            str(tmp_path),
            "execution_environment",
            "gperf_heap",
            EventManager(),
        )
        # The environment's logger does not propagate, so caplog's handler is
        # attached to it; caplog puts the level it sets back. A record that
        # reaches the handler twice is counted once.
        caplog.set_level(logging.WARNING, logger=env.logger.name)
        env.logger.addHandler(caplog.handler)
        try:
            for service in (iut, tester):
                env.setup_environment(
                    services_managers=[service],
                    test_config=MagicMock(spec=TestConfig),
                    global_config=GlobalConfig(),
                    timestamp="ts1",
                    plugin_manager=MagicMock(),
                )
        finally:
            env.logger.removeHandler(caplog.handler)
        assert iut.run_cmd["pre_run_cmds"] and not tester.run_cmd["pre_run_cmds"]
        records = {id(record): record for record in caplog.records}.values()
        return [
            record.getMessage()
            for record in records
            if record.name == env.logger.name and record.levelno >= logging.WARNING
        ]

    @pytest.mark.parametrize(
        "fields, heapcheck",
        [
            ({"enable_leak_check": True}, "normal"),
            ({"enable_leak_check": True, "leak_check_at_exit": False}, "local"),
            ({"heap_check_type": "strict"}, "strict"),
        ],
    )
    def test_the_leak_check_warns_once_naming_the_wrapped_service(
        self, tmp_path, caplog, fields, heapcheck
    ):
        [warning] = self._warnings(tmp_path, caplog, **fields)

        assert "picoquic_server" in warning
        assert "ivy_client" not in warning
        assert f"HEAPCHECK={heapcheck}" in warning
        assert "exit with status 1" in warning
        assert "ends the run early" in warning

    def test_without_a_leak_check_nothing_warns(self, tmp_path, caplog):
        assert self._warnings(tmp_path, caplog) == []

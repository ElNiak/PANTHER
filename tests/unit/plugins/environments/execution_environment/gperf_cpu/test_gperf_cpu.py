"""Comprehensive unit tests for GperfCpuEnvironment.

Tests CPU profiling functionality, configuration handling, and command generation.
"""

import os
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.service import ImplementationConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gperf_cpu.config_schema import (
    GperfCpuConfig,
)
from panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu import (
    GperfCpuEnvironment,
)


class TestGperfCpuEnvironmentInitialization:
    """Test suite for GperfCpuEnvironment initialization."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_basic_initialization(self, mock_std_init, temp_output_dir, event_manager):
        """Test basic GperfCpuEnvironment initialization."""
        config = GperfCpuConfig()

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        assert env.env_config_to_test == config
        assert env.output_dir == temp_output_dir
        assert env.env_type == "execution"
        assert env.env_sub_type == "gperf_cpu"
        assert env.event_manager == event_manager

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_plugin_registration_decorator(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test that plugin is properly decorated with registration info."""
        # Check if the plugin decorator was applied
        assert hasattr(GperfCpuEnvironment, "_PLUGIN_MANIFEST")

        manifest = GperfCpuEnvironment._PLUGIN_MANIFEST
        assert manifest.name == "gperf_cpu"
        assert manifest.version == "1.0.0"
        assert (
            manifest.description == "Google Performance Tools CPU profiling environment"
        )
        assert "cpu_profiling" in manifest.capabilities
        assert "performance_analysis" in manifest.capabilities
        assert "libgoogle-perftools-dev" in manifest.external_dependencies

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_inheritance_chain(self, mock_std_init, temp_output_dir, event_manager):
        """Test that GperfCpuEnvironment has correct inheritance."""
        from panther.plugins.environments.execution_environment.base_execution_environment import (
            BaseExecutionEnvironment,
        )

        config = GperfCpuConfig()
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        assert isinstance(env, BaseExecutionEnvironment)
        assert isinstance(env, GperfCpuEnvironment)


class TestGperfCpuConfigurationHandling:
    """Test suite for configuration handling."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_config_value_from_typed_config(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test that config values come directly from env_config_to_test."""
        config = GperfCpuConfig(
            profiler_library="/custom/path/libprofiler.so",
            sampling_frequency=200,
        )

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        assert (
            env._get_config_value("profiler_library") == "/custom/path/libprofiler.so"
        )
        assert env._get_config_value("sampling_frequency") == 200
        assert env._get_config_value("nonexistent", "default") == "default"

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_custom_profiler_library_in_setup(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test that custom profiler library is used in setup."""
        config = GperfCpuConfig(profiler_library="/custom/path/libprofiler.so")

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        mock_service = Mock()
        mock_service.service_config_to_test.implementation.gperf_compatible = True

        with patch(
            "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu.create_execution_environment_builder"
        ) as mock_builder:
            mock_cmd_builder = Mock()
            mock_cmd_builder.register_output_file.return_value = "/tmp/cpu.prof"
            mock_cmd_builder.service_name = "test_service"
            mock_cmd_builder.build_and_apply.return_value = []
            mock_builder.return_value = mock_cmd_builder

            env._setup_plugin_specific_environment([mock_service], "test_timestamp")

            # Verify the custom library path was used in the wrapper
            calls = mock_cmd_builder.add_wrapper_command.call_args_list
            assert len(calls) > 0
            wrapper = calls[0][1]["main_command_wrapper"]
            assert "LD_PRELOAD=/custom/path/libprofiler.so" in wrapper


class TestGperfCpuCommandGeneration:
    """Test suite for command generation functionality."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_basic(self, mock_std_init, temp_output_dir, event_manager):
        """Test basic command generation."""
        config = GperfCpuConfig(
            profiler_library="/usr/lib/libprofiler.so",
            sampling_frequency=100,
            use_realtime_signal=True,
        )

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        command = env.to_command(output_file="/tmp/test.prof")

        expected_parts = [
            "env LD_PRELOAD=/usr/lib/libprofiler.so",
            "CPUPROFILE=/tmp/test.prof",
            "CPUPROFILE_FREQUENCY=100",
            "CPUPROFILE_REALTIME=1",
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
        config = GperfCpuConfig()

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should use default output file
        assert "CPUPROFILE=/tmp/cpu_profile.prof" in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_custom_output_from_config(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test command generation with output file from config."""
        config = GperfCpuConfig(output_file="/custom/output.prof")

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        command = env.to_command()

        assert "CPUPROFILE=/custom/output.prof" in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_default_profiler_library(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test command generation with default profiler library."""
        config = GperfCpuConfig()

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should use default profiler library
        assert "LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libprofiler.so.0" in command

    def test_profiler_library_description_names_the_default_library(self):
        """The field's description names the library preloaded when it is None."""
        description = GperfCpuConfig.model_fields["profiler_library"].description

        assert "/usr/lib/x86_64-linux-gnu/libprofiler.so.0" in description
        assert "LD_LIBRARY_PATH" not in description

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_minimal_config(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test command generation with minimal configuration."""
        config = GperfCpuConfig()

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should only include basic environment variables
        assert "env LD_PRELOAD=" in command
        assert "CPUPROFILE=" in command
        assert "CPUPROFILE_FREQUENCY=" not in command  # Should not be present
        assert "CPUPROFILE_REALTIME=" not in command  # Should not be present


class TestGperfCpuPluginSpecificSetup:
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
        "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_plugin_specific_environment_single_service(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with single gperf-compatible service."""
        config = GperfCpuConfig()
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.return_value = "/tmp/cpu.prof"
        mock_cmd_builder.service_name = "test_service"
        mock_cmd_builder.build_and_apply.return_value = ["command1", "command2"]
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        with patch.object(env, "modify_service_commands") as mock_modify:
            env._setup_plugin_specific_environment([service], "test_timestamp")

            # Verify builder was created correctly
            mock_builder.assert_called_once_with(
                service=service,
                environment_name="gperf_cpu",
                timestamp="test_timestamp",
                register_output_callback=env.register_output_file,
                logger=env.logger,
            )

            # Verify output file registration (first call is for cpu_profile)
            mock_cmd_builder.register_output_file.assert_any_call(
                file_type="cpu_profile",
                extension="prof",
                description="CPU profile data",
            )

            # Verify the wrapper was added
            mock_cmd_builder.add_wrapper_command.assert_called_once()

            # Verify build_and_apply was called
            mock_cmd_builder.build_and_apply.assert_called_once_with(mock_modify)

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_plugin_specific_environment_incompatible_service(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test setup skips incompatible services."""
        config = GperfCpuConfig()
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        # Create incompatible service
        service = self.create_mock_service(gperf_compatible=False)

        mock_logger = MagicMock()
        env._logger = mock_logger

        with patch(
            "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu.create_execution_environment_builder"
        ) as mock_builder:
            env._setup_plugin_specific_environment([service], "test_timestamp")

            # Should not create builder for incompatible service
            mock_builder.assert_not_called()

            # Should log skip message
            mock_logger.debug.assert_called_with(
                "Skipping gperf CPU profiling for %s (not gperf compatible)",
                "test_service",
            )

    @patch(
        "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_with_pdf_generation(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with PDF generation enabled."""
        config = GperfCpuConfig(generate_pdf=True, pprof_options=["--lines"])
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.side_effect = [
            "/tmp/cpu.prof",
            "/tmp/cpu.pdf",
        ]
        mock_cmd_builder.service_name = "test_service"
        mock_cmd_builder.build_and_apply.return_value = []
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        env._setup_plugin_specific_environment([service], "test_timestamp")

        # Verify both profile and PDF files were registered
        assert mock_cmd_builder.register_output_file.call_count == 2

        # Verify post-processing was added for PDF generation
        mock_cmd_builder.add_post_processing.assert_called_once()
        post_processing_call = mock_cmd_builder.add_post_processing.call_args

        assert post_processing_call[1]["input_file"] == "/tmp/cpu.prof"
        assert post_processing_call[1]["output_file"] == "/tmp/cpu.pdf"
        pprof_line = post_processing_call[1]["processing_command"].splitlines()[-1]
        assert pprof_line.strip().startswith("google-pprof --pdf --lines ")

    @patch(
        "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_with_function_filtering(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with function include/exclude filtering."""
        config = GperfCpuConfig(
            generate_pdf=True,
            exclude_functions=["malloc", "free"],
            include_only_functions=["main", "process_data"],
        )
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.side_effect = [
            "/tmp/cpu.prof",
            "/tmp/cpu.pdf",
        ]
        mock_cmd_builder.service_name = "test_service"
        mock_cmd_builder.build_and_apply.return_value = []
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        env._setup_plugin_specific_environment([service], "test_timestamp")

        # Verify post-processing includes filtering options
        post_processing_call = mock_cmd_builder.add_post_processing.call_args
        processing_command = post_processing_call[1]["processing_command"]

        assert "--ignore 'malloc|free' " in processing_command
        assert processing_command.count("--ignore") == 1
        assert "--focus 'main|process_data' " in processing_command
        assert processing_command.count("--focus") == 1

    @patch(
        "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_multiple_services(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with multiple services (compatible and incompatible)."""
        config = GperfCpuConfig()
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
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
        mock_cmd_builder.register_output_file.return_value = "/tmp/cpu.prof"
        mock_cmd_builder.service_name = "test_service"
        mock_cmd_builder.build_and_apply.return_value = []
        mock_builder.return_value = mock_cmd_builder

        services = [service1, service2, service3]

        env._setup_plugin_specific_environment(services, "test_timestamp")

        # Should create builder for 2 compatible services (service1 and service3)
        assert mock_builder.call_count == 2


class TestGperfCpuEnvironmentUpdates:
    """Test suite for environment update functionality."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_update_environment(self, mock_std_init, temp_output_dir, event_manager):
        """Test environment update functionality."""
        config = GperfCpuConfig()
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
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
            "Updated environment for gperf CPU profiling execution"
        )


class TestGperfCpuErrorHandling:
    """Test suite for error handling and edge cases."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_service_without_service_name_attribute(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test handling service without service_name attribute."""
        config = GperfCpuConfig()
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        # Create service without service_name attribute
        service = Mock()
        service.service_config_to_test.implementation.gperf_compatible = False
        del service.service_name  # Remove service_name attribute
        service.__class__.__name__ = "TestServiceManager"

        mock_logger = MagicMock()
        env._logger = mock_logger

        env._setup_plugin_specific_environment([service], "test_timestamp")

        # Should use class name as fallback
        mock_logger.debug.assert_called_with(
            "Skipping gperf CPU profiling for %s (not gperf compatible)",
            "TestServiceManager",
        )

    @patch(
        "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_empty_services_list(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with empty services list."""
        config = GperfCpuConfig()
        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        env._setup_plugin_specific_environment([], "test_timestamp")

        # Should not create any builders
        mock_builder.assert_not_called()

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_config_with_none_values(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test configuration with None values."""
        config = GperfCpuConfig(
            profiler_library=None, sampling_frequency=None, output_file=None
        )

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should use defaults for None values
        assert "/usr/lib/x86_64-linux-gnu/libprofiler.so.0" in command
        assert "/tmp/cpu_profile.prof" in command
        assert "CPUPROFILE_FREQUENCY=" not in command


class TestGperfCpuIntegration:
    """Integration-like tests within unit test scope."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_full_workflow_simulation(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test a full workflow simulation."""
        config = GperfCpuConfig(
            profiler_library="/usr/lib/libprofiler.so",
            sampling_frequency=100,
            generate_pdf=True,
            pprof_options=["--lines"],
        )

        env = GperfCpuEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="gperf_cpu",
            event_manager=event_manager,
        )

        # Test command generation
        command = env.to_command(output_file="/tmp/test.prof")

        assert "env LD_PRELOAD=/usr/lib/libprofiler.so" in command
        assert "CPUPROFILE=/tmp/test.prof" in command
        assert "CPUPROFILE_FREQUENCY=100" in command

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
    """Set gperf_cpu up for one service with the real command builder."""
    env = GperfCpuEnvironment(
        config or GperfCpuConfig(),
        str(tmp_path),
        "execution_environment",
        "gperf_cpu",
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


class TestGperfCpuProfilesByDefault:
    """An implementation profiles unless it sets gperf_compatible to false."""

    def test_an_implementation_that_does_not_set_the_field_is_profiled(self, tmp_path):
        service = _service_with(ImplementationConfig(name="picoquic", type="iut"))

        env = _set_up(tmp_path, service)

        wrapper = env.to_command(output_file="/app/logs/server_cpu_profile_ts1.prof")
        writes = [
            command
            for command in service.run_cmd["pre_run_cmds"]
            if "cat > /app/logs/server_exec_env_wrappers.txt" in command
        ]
        assert len(writes) == 1
        assert f'\n{wrapper} "$@"\nEOF\n' in writes[0]

    def test_gperf_compatible_false_still_skips_the_service(self, tmp_path):
        service = _service_with(
            ImplementationConfig(name="picoquic", type="iut", gperf_compatible=False)
        )

        _set_up(tmp_path, service)

        assert service.run_cmd == {"pre_run_cmds": [], "post_run_cmds": []}
        assert service.environments == {}


@pytest.fixture
def fresh_event_manager():
    """Reset the process-wide EventManager before and after the test."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def _post_run_commands(service):
    """Return the text of each post-run command the setup gave the service."""
    return [
        command["command"] if isinstance(command, dict) else str(command)
        for command in service.run_cmd["post_run_cmds"]
    ]


PROFILE = "/app/logs/server_cpu_profile_ts1.prof"


@pytest.mark.usefixtures("fresh_event_manager")
class TestGperfCpuChildProfiles:
    """profile_children false removes the children's profiles after the run."""

    def _service(self):
        return _service_with(ImplementationConfig(name="picoquic", type="iut"))

    def test_by_default_no_step_removes_a_profile(self, tmp_path):
        service = self._service()

        _set_up(tmp_path, service)

        assert not any("rm -f" in cmd for cmd in _post_run_commands(service))

    def test_profile_children_false_adds_one_step_removing_the_child_profiles(
        self, tmp_path
    ):
        default_service = self._service()
        _set_up(tmp_path / "default", default_service)
        service = self._service()

        _set_up(
            tmp_path / "no_children", service, GperfCpuConfig(profile_children=False)
        )

        default_commands = _post_run_commands(default_service)
        commands = _post_run_commands(service)
        added = [cmd for cmd in commands if cmd not in default_commands]
        assert len(commands) == len(default_commands) + 1
        assert len(added) == 1
        assert f'if [ -f "{PROFILE}" ]; then' in added[0]
        assert f"rm -f {PROFILE}_* ||" in added[0]

    def test_without_the_pdf_the_removal_is_the_one_added_step(self, tmp_path):
        default_service = self._service()
        _set_up(
            tmp_path / "default", default_service, GperfCpuConfig(generate_pdf=False)
        )
        service = self._service()

        _set_up(
            tmp_path / "no_children",
            service,
            GperfCpuConfig(generate_pdf=False, profile_children=False),
        )

        default_commands = _post_run_commands(default_service)
        commands = _post_run_commands(service)
        added = [cmd for cmd in commands if cmd not in default_commands]
        assert len(commands) == len(default_commands) + 1
        assert len(added) == 1
        assert f'if [ -f "{PROFILE}" ]; then' in added[0]
        assert f"rm -f {PROFILE}_* ||" in added[0]

    def test_the_removal_runs_after_the_pdf_step(self, tmp_path):
        service = self._service()

        _set_up(tmp_path, service, GperfCpuConfig(profile_children=False))

        commands = _post_run_commands(service)
        pdf_steps = [
            i for i, cmd in enumerate(commands) if " google-pprof --pdf" in cmd
        ]
        removals = [i for i, cmd in enumerate(commands) if f"rm -f {PROFILE}_*" in cmd]
        assert len(pdf_steps) == 1
        assert len(removals) == 1
        assert pdf_steps[0] < removals[0]

    @pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
    def test_the_removal_deletes_the_child_profiles_and_nothing_else(self, tmp_path):
        service = self._service()
        _set_up(tmp_path / "setup", service, GperfCpuConfig(profile_children=False))
        removals = [
            cmd for cmd in _post_run_commands(service) if f"rm -f {PROFILE}_*" in cmd
        ]
        assert len(removals) == 1
        logs = tmp_path / "logs"
        if any(char.isspace() for char in str(logs)):
            # The rendered command is unquoted, as in production, where the log
            # directory holds no whitespace: here bash would split the path and
            # rm could reach outside tmp_path.
            pytest.skip("the base temp path holds whitespace")
        logs.mkdir()
        command = removals[0].replace("/app/logs", str(logs))
        main = logs / "server_cpu_profile_ts1.prof"
        kept = [
            main,
            logs / "server_cpu_profile_ts1.prof.bak",
            logs / "server_cpu_profile_pdf_ts1.pdf",
        ]
        children = [
            logs / "server_cpu_profile_ts1.prof_123",
            logs / "server_cpu_profile_ts1.prof_4567",
        ]
        for path in kept + children:
            path.write_bytes(b"profile")

        result = subprocess.run(
            ["bash", "-c", command], capture_output=True, text=True, check=False
        )

        assert result.returncode == 0, result.stderr
        assert [path.name for path in kept if not path.exists()] == []
        assert [path.name for path in children if path.exists()] == []


@pytest.mark.usefixtures("fresh_event_manager")
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestGperfCpuPdfStep:
    """The PDF step gives pprof the program that the profile's memory map names."""

    def _run(self, tmp_path, profile, name="google-pprof", **fields):
        """Run the PDF step on a profile; return pprof's arguments and the log.

        The stand-in pprof writes its arguments to the PDF, and fails on an
        empty profile, as pprof does.
        """
        service = _service_with(ImplementationConfig(name="picoquic", type="iut"))
        _set_up(tmp_path / "setup", service, GperfCpuConfig(**fields))
        [command] = _post_run_commands(service)
        logs = tmp_path / "logs"
        logs.mkdir()
        (logs / "server_cpu_profile_ts1.prof").write_bytes(profile)
        tools = tmp_path / "tools"
        tools.mkdir()
        pprof = tools / name
        pprof.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@"\nfor last in "$@"; do :; done\n'
            'test -s "$last"\n'
        )
        pprof.chmod(0o755)

        result = subprocess.run(
            ["bash", "-c", command.replace("/app/logs", str(logs))],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
        )

        assert result.returncode == 0, result.stderr
        arguments = (logs / "server_cpu_profile_pdf_ts1.pdf").read_text().splitlines()
        return (
            [argument.replace(str(logs), "/app/logs") for argument in arguments],
            (logs / "server_exec_env_setup.log").read_text(),
        )

    @staticmethod
    def _profile(program):
        """Return a profile whose map follows its binary samples on one line."""
        return (
            b"\x00\x00\x00\x00\x03\x00\xff\xfe\n\x80"
            + f"00400000-0048a000 r-xp 00000000 08:01 1234      {program}\n".encode()
            + b"7f1200000000-7f1200178000 r-xp 00022000 08:01 9  /usr/lib/libc.so\n"
        )

    @pytest.mark.parametrize(
        "program",
        ["/usr/local/bin/picoquicdemo", "/opt/my server/bin/picoquic demo"],
        ids=["plain", "with_spaces"],
    )
    def test_google_pprof_gets_the_program_before_the_profile(self, tmp_path, program):
        arguments, setup_log = self._run(tmp_path, self._profile(program))

        assert arguments == ["--pdf", program, PROFILE]
        assert "Failed" not in setup_log

    def test_pprof_binary_is_a_declared_field(self):
        assert GperfCpuConfig.model_fields["pprof_binary"].default == "google-pprof"

    def test_pprof_binary_names_the_command_that_runs(self, tmp_path):
        arguments, setup_log = self._run(
            tmp_path,
            self._profile("/bin/server"),
            name="other-pprof",
            pprof_binary="other-pprof",
        )

        assert arguments == ["--pdf", "/bin/server", PROFILE]
        assert "Failed" not in setup_log

    def test_each_filter_list_reaches_pprof_as_one_expression(self, tmp_path):
        arguments, _ = self._run(
            tmp_path,
            self._profile("/bin/server"),
            exclude_functions=["malloc", "free"],
            include_only_functions=["quic_.*"],
        )

        assert arguments == [
            "--pdf",
            "--ignore",
            "malloc|free",
            "--focus",
            "quic_.*",
            "/bin/server",
            PROFILE,
        ]

    def test_an_empty_profile_is_reported_as_a_failed_pdf(self, tmp_path):
        # The profile a killed server leaves: it names no program, so pprof gets
        # the profile alone and its failure is logged.
        arguments, setup_log = self._run(tmp_path, b"")

        assert arguments == ["--pdf", PROFILE]
        assert setup_log.splitlines()[0] == "Failed to generate CPU profile PDF"


@pytest.mark.usefixtures("fresh_event_manager")
class TestGperfCpuOutputsCarryTheirDescription:
    """Each registered output keeps its description and primary flag."""

    def test_the_profile_is_registered_as_a_described_primary_output(self, tmp_path):
        service = _service_with(ImplementationConfig(name="picoquic", type="iut"))

        env = _set_up(tmp_path, service)

        entry = env.output_files["cpu_profile_server"]
        assert entry["path"] == PROFILE
        assert entry["description"] == "CPU profile data"
        assert entry["is_primary"] is True

    def test_the_metadata_reports_them_whether_or_not_the_file_exists(self, tmp_path):
        service = _service_with(ImplementationConfig(name="picoquic", type="iut"))
        env = _set_up(tmp_path, service)

        missing = env.get_output_metadata()["cpu_profile_server"]
        host_file = tmp_path / "logs" / "server" / "server_cpu_profile_ts1.prof"
        host_file.parent.mkdir(parents=True)
        host_file.write_bytes(b"profile")
        found = env.get_output_metadata()["cpu_profile_server"]

        assert missing["error"] == "File not found"
        assert found["size_bytes"] == len(b"profile")
        for metadata in (missing, found):
            assert metadata["description"] == "CPU profile data"
            assert metadata["is_primary"] is True

    def test_the_pdf_made_after_the_run_is_a_described_secondary_output(self, tmp_path):
        service = _service_with(ImplementationConfig(name="picoquic", type="iut"))

        env = _set_up(tmp_path, service)

        entry = env.output_files["cpu_profile_pdf_server"]
        metadata = env.get_output_metadata()["cpu_profile_pdf_server"]
        for record in (entry, metadata):
            assert record["description"] == "CPU profile PDF generation"
            assert record["is_primary"] is False

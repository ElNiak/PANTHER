"""Comprehensive unit tests for StraceEnvironment.

Tests system call tracing functionality, configuration handling, and command generation.
"""

import inspect
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.command_generation_utils import (  # noqa: E501
    ExecutionEnvironmentCommandBuilder,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)
from panther.plugins.services.services_interface import IServiceManager


def _post_processing_calls(command_builder):
    """Return each add_post_processing call's arguments, by parameter name.

    Each call is bound to the method's signature, so a call passing its
    arguments by position reads the same as one passing them by keyword.

    Args:
        command_builder: The mock command builder the plugin was given.

    Returns:
        A list of dicts from parameter name to value, defaults included, in
        call order.
    """
    signature = inspect.signature(
        ExecutionEnvironmentCommandBuilder.add_post_processing
    )
    calls = []
    for call in command_builder.add_post_processing.call_args_list:
        bound = signature.bind(command_builder, *call.args, **call.kwargs)
        bound.apply_defaults()
        calls.append(dict(bound.arguments))
    return calls


def _post_processing_steps(command_builder):
    """Return each add_post_processing call's file type, input file and output file.

    Args:
        command_builder: The mock command builder the plugin was given.

    Returns:
        A list of (file_type, input_file, output_file) tuples, in call order.
    """
    return [
        (arguments["file_type"], arguments["input_file"], arguments["output_file"])
        for arguments in _post_processing_calls(command_builder)
    ]


class TestStraceEnvironmentInitialization:
    """Test suite for StraceEnvironment initialization."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_basic_initialization(self, mock_std_init, temp_output_dir, event_manager):
        """Test basic StraceEnvironment initialization."""
        config = StraceConfig()

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        assert env.env_config_to_test == config
        assert env.output_dir == temp_output_dir
        assert env.env_type == "execution"
        assert env.env_sub_type == "strace"
        assert env.event_manager == event_manager

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_plugin_registration_decorator(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test that plugin is properly decorated with registration info."""
        # Check if the plugin decorator was applied
        assert hasattr(StraceEnvironment, "_PLUGIN_MANIFEST")

        manifest = StraceEnvironment._PLUGIN_MANIFEST
        assert manifest.name == "strace"
        assert manifest.version == "1.0.0"
        assert manifest.description == "System call tracing execution environment"
        assert "syscall_tracing" in manifest.capabilities
        assert "performance_analysis" in manifest.capabilities
        assert "debugging" in manifest.capabilities
        assert "strace>=4.0" in manifest.external_dependencies

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_inheritance_chain(self, mock_std_init, temp_output_dir, event_manager):
        """Test that StraceEnvironment has correct inheritance."""
        from panther.plugins.environments.execution_environment.base_execution_environment import (
            BaseExecutionEnvironment,
        )

        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        assert isinstance(env, BaseExecutionEnvironment)
        assert isinstance(env, StraceEnvironment)


class TestStraceConfigurationHandling:
    """Test suite for configuration handling."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_get_config_value_returns_field(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test that _get_config_value reads directly from env_config_to_test."""
        config = StraceConfig(timeout=120)

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )
        env.env_config_to_test = config

        assert env._get_config_value("timeout") == 120
        assert env._get_config_value("strace_binary") == "/usr/bin/strace"
        assert env._get_config_value("nonexistent_field", "fallback") == "fallback"


class TestStraceOutputPatterns:
    """Test suite for output pattern functionality."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_get_output_patterns(self, mock_std_init, temp_output_dir, event_manager):
        """Test strace-specific output patterns."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        patterns = env.get_output_patterns()

        expected_patterns = [
            ("strace_log", "strace_{service_name}.log"),
            ("strace_summary", "strace_summary_{service_name}.txt"),
            ("syscall_stats", "strace_stats_{service_name}.log"),
            ("timing", "strace_timing_{service_name}.log"),
        ]

        assert patterns == expected_patterns

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_get_additional_output_discovery_patterns(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test additional output discovery patterns."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        patterns = env.get_additional_output_discovery_patterns()

        expected_patterns = {
            "strace_child": ["strace_*_child_*.log"],
            "strace_error": ["*strace*.err", "*strace*error*"],
            "strace_filtered": ["strace_filtered_*.log"],
        }

        assert patterns == expected_patterns


class TestStraceCommandGeneration:
    """Test suite for strace command generation."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_strace_command_basic(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test basic strace command generation."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        command = env._build_strace_command("/tmp/strace.log")
        setup_commands = env._strace_setup_commands("/tmp/strace.log", "svc")

        # Check basic command structure
        assert "mkdir -p /tmp" in setup_commands[0]
        assert "mkdir" not in command
        assert "/usr/bin/strace" in command
        assert "-o /tmp/strace.log" in command
        assert "-tt" in command  # Timestamps

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_strace_command_with_kernel_stack(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test strace command generation with kernel stack enabled on x86_64."""
        config = StraceConfig(include_kernel_stack=True)

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
            target_platform="linux/amd64",
        )

        command = env._build_strace_command("/tmp/strace.log")

        assert "-k" in command  # Kernel stack option only for an x86 image

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_strace_command_with_excluded_syscalls(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test strace command generation with excluded syscalls."""
        config = StraceConfig(excluded_syscalls=["nanosleep", "gettimeofday"])

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        command = env._build_strace_command("/tmp/strace.log")

        assert "-e trace=!nanosleep,gettimeofday" in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_strace_command_with_network_focus(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test strace command generation with network syscalls focus."""
        # Must disable trace_all_syscalls to allow network-focused tracing
        config = StraceConfig(
            trace_network_syscalls=True,
            trace_all_syscalls=False,
        )

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        command = env._build_strace_command("/tmp/strace.log")

        assert (
            "-e trace=network,read,write,send,recv,connect,bind,listen,accept"
            in command
        )

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_strace_command_with_timeout(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test strace command generation with timeout: strace runs under it."""
        config = StraceConfig(timeout=30)

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        command = env._build_strace_command("/tmp/strace.log")

        assert command.startswith("timeout 30 /usr/bin/strace -o /tmp/strace.log ")
        assert command.count("timeout") == 1

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_strace_command_with_additional_parameters(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test strace command generation with additional parameters."""
        config = StraceConfig(additional_parameters=["-f", "-v"])

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        command = env._build_strace_command("/tmp/strace.log")

        assert "-f -v" in command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_build_strace_command_typed_config(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test strace command generation reads config fields directly."""
        config = StraceConfig(
            include_kernel_stack=True, timeout=45, additional_parameters=["-c"]
        )

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
            target_platform="linux/amd64",
        )

        command = env._build_strace_command("/tmp/strace.log")

        assert "-k" in command
        assert command.startswith("timeout 45 /usr/bin/strace ")
        assert "-c" in command


class TestStraceCommandInterface:
    """Test suite for to_command interface."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_basic(self, mock_std_init, temp_output_dir, event_manager):
        """Test basic to_command functionality."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        command = env.to_command(output_file="/tmp/test.log")
        setup_commands = env._strace_setup_commands("/tmp/test.log", "svc")

        assert "mkdir -p /tmp" in setup_commands[0]
        assert "mkdir" not in command
        assert "/usr/bin/strace" in command
        assert "-o /tmp/test.log" in command
        assert command.endswith(" --")


class TestStraceAnalysisCommands:
    """Test suite for strace analysis and post-processing."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_add_strace_analysis_commands_basic(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test basic strace analysis command generation."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        # Create mock command builder
        mock_builder = Mock()
        mock_builder.service_name = "test_service"

        env._add_strace_analysis_commands(
            mock_builder, "/tmp/strace.log", "/tmp/summary.txt"
        )

        # Verify post-processing was added
        mock_builder.add_post_processing.assert_called_once()

        # Verify the post-processing command content
        [arguments] = _post_processing_calls(mock_builder)
        processing_command = arguments["processing_command"]

        assert "Strace Analysis for test_service" in processing_command
        assert "Top 20 System Calls" in processing_command
        assert "Network Activity Summary" in processing_command
        assert "Error Analysis" in processing_command
        assert "Performance Insights" in processing_command
        assert "/tmp/strace.log" in processing_command
        assert "/tmp/summary.txt" in processing_command

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_add_strace_analysis_commands_with_generate_detailed(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """A config built with generate_detailed_analysis True adds the detailed step.

        The summary step and the detailed step are both added, and the detailed
        report's output file is registered as strace_detailed.
        """
        config = StraceConfig(generate_detailed_analysis=True)

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        # Create mock command builder
        mock_builder = Mock()
        mock_builder.service_name = "test_service"
        mock_builder.register_output_file.return_value = "/tmp/detailed.txt"

        env._add_strace_analysis_commands(
            mock_builder, "/tmp/strace.log", "/tmp/summary.txt"
        )

        # The summary step, then the detailed step writing the registered file,
        # each reading the strace log
        assert _post_processing_steps(mock_builder) == [
            ("strace_summary", "/tmp/strace.log", "/tmp/summary.txt"),
            ("strace_detailed", "/tmp/strace.log", "/tmp/detailed.txt"),
        ]

        # Verify detailed file was registered
        mock_builder.register_output_file.assert_called_once_with(
            file_type="strace_detailed",
            extension="detailed.txt",
            description="Detailed strace analysis",
        )


class TestStracePluginSpecificSetup:
    """Test suite for plugin-specific environment setup."""

    def create_mock_service(self, service_name="test_service", has_run_cmd=True):
        """Helper to create mock service."""
        service = Mock(spec=IServiceManager)
        service.service_name = service_name
        if has_run_cmd:
            service.run_cmd = {"pre_run_cmds": []}
        return service

    @patch(
        "panther.plugins.environments.execution_environment.strace.strace.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_plugin_specific_environment_single_service(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with single service."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.side_effect = [
            "/tmp/strace.log",
            "/tmp/summary.txt",
        ]
        mock_cmd_builder.service_name = "test_service"
        mock_cmd_builder.build_and_apply.return_value = ["command1", "command2"]
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        with patch.object(env, "register_output_file") as mock_register:
            with patch.object(env, "modify_service_commands") as mock_modify:
                env._setup_plugin_specific_environment([service], "test_timestamp")

                # Verify builder was created correctly
                mock_builder.assert_called_once_with(
                    service=service,
                    environment_name="strace",
                    timestamp="test_timestamp",
                    register_output_callback=mock_register,
                    logger=env.logger,
                )

                # Verify output files were registered
                assert mock_cmd_builder.register_output_file.call_count == 2

                # Verify wrapper command was added
                mock_cmd_builder.add_wrapper_command.assert_called_once()

                # Verify post-processing was added
                mock_cmd_builder.add_post_processing.assert_called()

                # Verify build_and_apply was called
                mock_cmd_builder.build_and_apply.assert_called_once_with(mock_modify)

    @patch(
        "panther.plugins.environments.execution_environment.strace.strace.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_multiple_services(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with multiple services."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.side_effect = [
            "/tmp/strace1.log",
            "/tmp/summary1.txt",  # First service
            "/tmp/strace2.log",
            "/tmp/summary2.txt",  # Second service
            "/tmp/strace3.log",
            "/tmp/summary3.txt",  # Third service
        ]
        mock_cmd_builder.service_name = "test_service"
        mock_builder.return_value = mock_cmd_builder

        # Create multiple services
        services = [
            self.create_mock_service("service1"),
            self.create_mock_service("service2"),
            self.create_mock_service("service3"),
        ]

        with patch.object(env, "register_output_file"):
            with patch.object(env, "modify_service_commands"):
                env._setup_plugin_specific_environment(services, "test_timestamp")

                # Should create builder for all 3 services
                assert mock_builder.call_count == 3

    @patch(
        "panther.plugins.environments.execution_environment.strace.strace.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_empty_services_list(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with empty services list."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        env._setup_plugin_specific_environment([], "test_timestamp")

        # Should not create any builders
        mock_builder.assert_not_called()

    @patch(
        "panther.plugins.environments.execution_environment.strace.strace.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_service_debugging_logs(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test that setup generates comprehensive debug logs."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.side_effect = [
            "/tmp/strace.log",
            "/tmp/summary.txt",
        ]
        mock_cmd_builder.service_name = "test_service"
        mock_cmd_builder.build_and_apply.return_value = []
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        mock_logger = MagicMock()
        env._logger = mock_logger

        with patch.object(env, "register_output_file"):
            with patch.object(env, "modify_service_commands"):
                env._setup_plugin_specific_environment([service], "test_timestamp")

                # Verify comprehensive logging occurred
                assert mock_logger.info.call_count >= 2  # Multiple info messages
                assert mock_logger.debug.call_count >= 4  # Multiple debug messages

                # Check for specific log messages
                log_calls = [str(call) for call in mock_logger.info.call_args_list]
                assert any("Setting up strace environment" in msg for msg in log_calls)
                assert any("Successfully configured strace" in msg for msg in log_calls)


class TestStraceEnvironmentUpdates:
    """Test suite for environment update functionality."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_update_environment(self, mock_std_init, temp_output_dir, event_manager):
        """Test environment update functionality."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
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
            "Updated environment for strace execution"
        )


class TestStraceErrorHandling:
    """Test suite for error handling and edge cases."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_service_without_service_name_attribute(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test handling service without service_name attribute."""
        config = StraceConfig()
        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        # Create service without service_name attribute
        service = Mock(spec=IServiceManager)
        del service.service_name  # Remove service_name attribute
        # A class of its own: a mock with a spec reports the spec's class,
        # and renaming that would rename IServiceManager itself.
        service.__class__ = type("TestStraceServiceManager", (), {})

        with patch(
            "panther.plugins.environments.execution_environment.strace.strace.create_execution_environment_builder"
        ) as mock_builder:
            mock_cmd_builder = Mock()
            mock_cmd_builder.register_output_file.side_effect = [
                "/tmp/strace.log",
                "/tmp/summary.txt",
            ]
            mock_cmd_builder.service_name = "TestStraceServiceManager"
            mock_builder.return_value = mock_cmd_builder

            mock_logger = MagicMock()
            env._logger = mock_logger

            with patch.object(env, "register_output_file"):
                with patch.object(env, "modify_service_commands"):
                    env._setup_plugin_specific_environment([service], "test_timestamp")

                    # Should handle missing service_name gracefully
                    log_calls = [str(call) for call in mock_logger.debug.call_args_list]
                    assert any("TestStraceServiceManager" in msg for msg in log_calls)

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_config_with_default_values(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test configuration with default values generates valid command."""
        config = StraceConfig()

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
        )

        command = env._build_strace_command("/tmp/strace.log")

        # Should handle default values gracefully
        assert "/usr/bin/strace" in command
        assert "-o /tmp/strace.log" in command
        # The default timeout (None) runs strace without a timeout wrapper
        assert command.startswith("/usr/bin/strace ")
        assert "timeout" not in command


class TestStraceIntegration:
    """Integration-like tests within unit test scope."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_full_workflow_simulation(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test a full workflow simulation."""
        config = StraceConfig(
            strace_binary="/usr/bin/strace",
            timeout=30,
            include_kernel_stack=True,
            trace_all_syscalls=False,
            trace_network_syscalls=True,
            additional_parameters=["-f"],
        )

        env = StraceEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="strace",
            event_manager=event_manager,
            target_platform="linux/amd64",
        )

        # Test command generation
        command = env._build_strace_command("/tmp/test_strace.log")
        setup_commands = env._strace_setup_commands("/tmp/test_strace.log", "svc")

        assert "mkdir -p /tmp" in setup_commands[0]
        assert command.startswith("timeout 30 /usr/bin/strace ")
        assert "-o /tmp/test_strace.log" in command
        assert "-k" in command  # Kernel stack (an x86 image)
        assert (
            "-e trace=network,read,write,send,recv,connect,bind,listen,accept"
            in command
        )
        assert "-f" in command  # Additional parameter

        cmd_interface = env.to_command(output_file="/tmp/interface_test.log")
        assert "-o /tmp/interface_test.log" in cmd_interface

        # Test output patterns
        patterns = env.get_output_patterns()
        assert len(patterns) == 4
        assert ("strace_log", "strace_{service_name}.log") in patterns

        # Test additional patterns
        additional = env.get_additional_output_discovery_patterns()
        assert "strace_child" in additional
        assert "strace_error" in additional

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


SERVICE = "server"
TIMESTAMP = "ts1"
LOG_FILE = f"/app/logs/{SERVICE}_strace_log_{TIMESTAMP}.log"
WRAPPER_WRITE = re.compile(
    r"cat > /app/logs/" + SERVICE + r"_exec_env_wrappers\.txt << 'EOF'\n(.*?)\nEOF",
    re.S,
)
NETWORK_CLASSES = "network,read,write,send,recv,connect,bind,listen,accept"


def _strace_options(config, tmp_path, monkeypatch):
    """Set strace up for one service through setup_environment, with the real builder.

    Returns the options between the output file and the "--" of the wrapper the
    pre-run commands write to the service's wrapper file, split as a shell would.
    """
    # strace adds -k (kernel stacks, on by default) only for x86 images.
    env = StraceEnvironment(
        config,
        str(tmp_path),
        "execution_environment",
        "strace",
        EventManager(),
        target_platform="linux/arm64",
    )
    service = SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    [wrapper] = [
        match.group(1)
        for command in service.run_cmd["pre_run_cmds"]
        for match in WRAPPER_WRITE.finditer(command)
    ]
    argv = shlex.split(wrapper)
    assert argv[:3] == ["/usr/bin/strace", "-o", LOG_FILE]
    assert argv[-2:] == ["--", "$@"]
    return argv[3:-2]


def test_the_default_wrapper_passes_each_flag_once(tmp_path, monkeypatch):
    options = _strace_options(StraceConfig(), tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f", "-e", "trace=all"]


def test_decode_fds_false_drops_the_fd_decoding_flag(tmp_path, monkeypatch):
    options = _strace_options(StraceConfig(decode_fds=False), tmp_path, monkeypatch)

    assert options == ["-tt", "-f", "-e", "trace=all"]


@pytest.mark.parametrize(
    "timestamp_format, flags",
    [("none", []), ("time", ["-t"]), ("relative", ["-r"]), ("unix", ["-ttt"])],
)
def test_timestamp_format_picks_the_timestamp_flag(
    tmp_path, monkeypatch, timestamp_format, flags
):
    config = StraceConfig(timestamp_format=timestamp_format)

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == flags + ["-yy", "-f", "-e", "trace=all"]


def test_the_default_timestamp_format_is_microseconds():
    assert StraceConfig().timestamp_format == "us"


def test_an_unknown_timestamp_format_is_refused():
    with pytest.raises(ValidationError, match="Timestamp format must be one of"):
        StraceConfig(timestamp_format="iso")


def test_trace_children_false_drops_the_follow_forks_flag(tmp_path, monkeypatch):
    config = StraceConfig(trace_children=False)

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-e", "trace=all"]


@pytest.mark.parametrize(
    "trace_network_syscalls, trace_file_syscalls, trace",
    [
        (False, True, ["-e", "trace=file"]),
        (True, True, ["-e", f"trace={NETWORK_CLASSES},file"]),
        (True, False, ["-e", f"trace={NETWORK_CLASSES}"]),
        (False, False, []),
    ],
)
def test_trace_file_syscalls_adds_the_file_class_to_the_traced_set(
    tmp_path, monkeypatch, trace_network_syscalls, trace_file_syscalls, trace
):
    config = StraceConfig(
        trace_all_syscalls=False,
        trace_network_syscalls=trace_network_syscalls,
        trace_file_syscalls=trace_file_syscalls,
    )

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f"] + trace


def test_trace_file_syscalls_is_not_read_when_every_syscall_is_traced(
    tmp_path, monkeypatch
):
    config = StraceConfig(trace_file_syscalls=True)

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f", "-e", "trace=all"]


def test_a_string_limit_passes_the_string_size_flag(tmp_path, monkeypatch):
    options = _strace_options(StraceConfig(string_limit=128), tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f", "-s", "128", "-e", "trace=all"]


def test_no_string_limit_leaves_strace_its_own_default(tmp_path, monkeypatch):
    config = StraceConfig()

    options = _strace_options(config, tmp_path, monkeypatch)

    assert config.string_limit is None
    assert "-s" not in options


STRACE_EXAMPLE = (
    Path(__file__).resolve().parents[6]
    / "experiment-config"
    / "examples"
    / "execution_environment"
    / "strace.yaml"
)
STRING_LIMIT_REFUSAL = "string_limit must be a non-negative integer or None"


def _load_a_strace_entry(entry, tmp_path, monkeypatch):
    """Load the strace example, its one entry replaced, as `panther run` loads it."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    data = yaml.safe_load(STRACE_EXAMPLE.read_text())
    data["tests"][0]["execution_environment"] = [{"type": "strace", **entry}]
    config_file = tmp_path / "strace.yaml"
    config_file.write_text(yaml.safe_dump(data))
    _, experiment = ConfigurationManager().load_full_config(str(config_file))
    [test] = experiment.tests
    [loaded] = test.execution_environment
    return loaded


@pytest.mark.parametrize(
    "string_limit",
    [-1, "-1", -1.0, "-0.5", "-0.9", True, False],
    ids=["int", "str", "float", "str-half", "str-near-zero", "true", "false"],
)
def test_a_negative_or_boolean_string_limit_is_refused(string_limit):
    with pytest.raises(ValidationError, match=STRING_LIMIT_REFUSAL):
        StraceConfig(string_limit=string_limit)


@pytest.mark.parametrize(
    "string_limit", [-1, True, "-0.5"], ids=["int", "true", "str-half"]
)
def test_a_negative_or_boolean_string_limit_is_refused_at_load(
    tmp_path, monkeypatch, string_limit
):
    with pytest.raises(ValidationError, match=STRING_LIMIT_REFUSAL):
        _load_a_strace_entry({"string_limit": string_limit}, tmp_path, monkeypatch)


@pytest.mark.parametrize(
    "string_limit, loaded", [(0, 0), ("64", 64), (128, 128), (None, None)]
)
def test_a_string_limit_of_zero_or_more_or_none_loads(
    tmp_path, monkeypatch, string_limit, loaded
):
    entry = _load_a_strace_entry({"string_limit": string_limit}, tmp_path, monkeypatch)

    assert entry.string_limit == loaded


@pytest.mark.parametrize(
    ("string_limit", "refusal"),
    [
        ("64.7", "with fractional part"),
        ("1.0e999", "is out of range"),
    ],
)
def test_a_decimal_string_limit_that_is_not_a_whole_number_is_refused(
    string_limit, refusal
):
    with pytest.raises(ValidationError, match=refusal):
        StraceConfig(string_limit=string_limit)


@pytest.mark.parametrize("field", ["timeout", "string_limit"])
@pytest.mark.parametrize(
    "value", ["-1_0", "-\u0661\u0660"], ids=["underscore", "arabic-indic-digits"]
)
def test_a_negative_spelling_the_conversion_refuses_gets_its_refusal(field, value):
    # float() reads both as -10, but the integer conversion reads only ASCII
    # digits without an underscore, so the refusal names the spelling, as it
    # does for '1_0'.
    with pytest.raises(
        ValidationError,
        match=re.escape(f"Invalid integer value '{value}' for field '{field}'"),
    ):
        StraceConfig(**{field: value})


@pytest.mark.parametrize(
    ("field", "refusal"),
    [
        ("timeout", "timeout must be 0 or more seconds or None"),
        ("string_limit", STRING_LIMIT_REFUSAL),
    ],
)
def test_a_negative_number_between_no_break_spaces_gets_the_sign_message(
    field, refusal
):
    # The surrounding whitespace, of any script, is dropped before the
    # spelling is read, as the integer conversion drops it. Read as a
    # spelling, '-0.5' would get the conversion's fractional-part refusal.
    with pytest.raises(ValidationError, match=refusal):
        StraceConfig(**{field: "\u00a0-0.5\u00a0"})


def test_the_file_class_description_names_only_syscalls_that_take_a_file_name():
    description = StraceConfig.model_fields["trace_file_syscalls"].description
    named = {
        name.strip()
        for examples in re.findall(r"\(([^)]*)\)", description)
        for name in examples.split(",")
    }
    # The text about the syscalls, before the sentence on when the field is read.
    syscall_text = description.split("Only read when")[0]

    assert {"open", "openat", "unlink"} <= named
    assert not named & {"read", "write"}
    assert not re.search(r"\b(read|write)\b", syscall_text)


def test_the_network_class_description_says_when_the_field_is_read():
    # Alone, trace_network_syscalls renders '-e trace=all': trace_all_syscalls
    # defaults to True, and the selected classes are read only without it.
    description = StraceConfig.model_fields["trace_network_syscalls"].description

    assert "Only read when trace_all_syscalls is False" in description


def test_the_network_class_description_names_the_syscalls_strace_traces(
    tmp_path, monkeypatch
):
    description = StraceConfig.model_fields["trace_network_syscalls"].description
    named = re.search(r"\(strace's (\w+) class plus ([^)]*)\)", description)
    config = StraceConfig(trace_all_syscalls=False, trace_network_syscalls=True)
    [traced] = [
        option
        for option in _strace_options(config, tmp_path, monkeypatch)
        if option.startswith("trace=")
    ]

    assert named is not None, description
    assert [named[1], *named[2].split(", ")] == traced.removeprefix("trace=").split(",")


def test_inject_errors_passes_the_injection_spec(tmp_path, monkeypatch):
    config = StraceConfig(inject_errors="connect:error=ECONNREFUSED:when=1")

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == [
        "-tt",
        "-yy",
        "-f",
        "-e",
        "trace=all",
        "-e",
        "inject=connect:error=ECONNREFUSED:when=1",
    ]


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"excluded_syscalls": ["read'"]}, id="excluded_syscalls"),
        pytest.param(
            {"additional_parameters": ["-e", "trace=read'"]},
            id="additional_parameters",
        ),
        pytest.param({"inject_errors": "connect:error='EIO"}, id="inject_errors"),
    ],
)
def test_a_wrapper_value_that_leaves_a_quote_open_fails_setup(
    tmp_path, monkeypatch, fields
):
    """The wrapper is checked on its own, outside the here-document that writes it."""
    with pytest.raises(ValueError, match="Command validation failed") as refusal:
        _strace_options(StraceConfig(**fields), tmp_path, monkeypatch)

    assert "Unbalanced single quotes" in str(refusal.value)


def test_every_flag_field_together(tmp_path, monkeypatch):
    config = StraceConfig(
        decode_fds=False,
        timestamp_format="unix",
        trace_children=False,
        trace_all_syscalls=False,
        trace_file_syscalls=True,
        string_limit=128,
        inject_errors="open:error=ENOENT",
    )

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == [
        "-ttt",
        "-s",
        "128",
        "-e",
        "trace=file,open",
        "-e",
        "inject=open:error=ENOENT",
    ]


@pytest.mark.parametrize(
    "class_field, inject_errors, trace",
    [
        ("trace_file_syscalls", "connect:error=EACCES", "trace=file,connect"),
        (
            "trace_file_syscalls",
            "connect,accept:error=EACCES:when=1",
            "trace=file,connect,accept",
        ),
        ("trace_file_syscalls", "connect,connect:error=EIO", "trace=file,connect"),
        ("trace_file_syscalls", "?connect:error=EACCES", "trace=file,?connect"),
        ("trace_network_syscalls", "connect:error=EACCES", f"trace={NETWORK_CLASSES}"),
        (
            "trace_network_syscalls",
            "connect,openat:error=EACCES",
            f"trace={NETWORK_CLASSES},openat",
        ),
        (
            "trace_file_syscalls",
            "accept4,epoll_wait:error=EIO",
            "trace=file,accept4,epoll_wait",
        ),
    ],
    ids=[
        "one-name",
        "two-names",
        "a-name-twice",
        "a-question-mark-name",
        "a-name-the-class-list-holds",
        "a-held-name-and-a-new-one",
        "names-with-a-digit-and-an-underscore",
    ],
)
def test_an_injected_syscall_joins_the_traced_classes(
    tmp_path, monkeypatch, class_field, inject_errors, trace
):
    config = StraceConfig(
        trace_all_syscalls=False, inject_errors=inject_errors, **{class_field: True}
    )

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f", "-e", trace, "-e", f"inject={inject_errors}"]


@pytest.mark.parametrize(
    "injected_set",
    ["%network", "/^send", "all", "none", "42", "connect@64", "_newselect"],
)
def test_an_injected_set_without_a_plain_name_leaves_the_trace_list_alone(
    tmp_path, monkeypatch, injected_set
):
    config = StraceConfig(
        trace_all_syscalls=False,
        trace_file_syscalls=True,
        inject_errors=f"{injected_set}:error=EIO",
    )

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == [
        "-tt",
        "-yy",
        "-f",
        "-e",
        "trace=file",
        "-e",
        f"inject={injected_set}:error=EIO",
    ]


@pytest.mark.parametrize(
    "fields, trace",
    [
        ({"trace_all_syscalls": False}, []),
        (
            {"trace_all_syscalls": False, "excluded_syscalls": ["read"]},
            ["-e", "trace=!read"],
        ),
        ({"excluded_syscalls": ["read"]}, ["-e", "trace=!read"]),
    ],
    ids=["no-class", "no-class-and-an-exclusion", "all-but-an-exclusion"],
)
def test_an_injected_syscall_does_not_narrow_a_trace_without_classes(
    tmp_path, monkeypatch, fields, trace
):
    config = StraceConfig(inject_errors="connect:error=EIO", **fields)

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f", *trace, "-e", "inject=connect:error=EIO"]


@pytest.mark.parametrize("inject_errors", [None, ""], ids=["none", "empty"])
def test_an_unset_injection_adds_no_option(tmp_path, monkeypatch, inject_errors):
    entry = _load_a_strace_entry(
        {
            "trace_all_syscalls": False,
            "trace_file_syscalls": True,
            "inject_errors": inject_errors,
        },
        tmp_path,
        monkeypatch,
    )

    options = _strace_options(entry, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f", "-e", "trace=file"]


@pytest.mark.parametrize(
    "inject_errors",
    [
        "!connect:error=EIO",
        "!connect,accept:error=EIO",
    ],
    ids=["one-name", "two-names"],
)
@pytest.mark.parametrize("trace_all_syscalls", [True, False])
def test_an_injection_into_a_negated_set_is_refused_at_load(
    tmp_path, monkeypatch, trace_all_syscalls, inject_errors
):
    entry = {"trace_all_syscalls": trace_all_syscalls, "inject_errors": inject_errors}

    with pytest.raises(ValidationError, match="inject_errors must not start with '!'"):
        _load_a_strace_entry(entry, tmp_path, monkeypatch)


@pytest.mark.parametrize(
    "excluded_syscalls, inject_errors, named",
    [
        (["connect"], "connect:error=EIO", "connect"),
        (["read", "connect"], "accept,connect:error=EIO", "connect"),
        (["connect"], "?connect:error=EIO", r"\?connect"),
        (["?connect"], "connect:error=EIO", "connect"),
        (["connect"], "accept, connect:error=EIO", "connect"),
        (["pread64"], "pread64:error=EIO", "pread64"),
    ],
    ids=[
        "one-name",
        "the-second-of-two-names",
        "a-question-mark-injected",
        "a-question-mark-excluded",
        "a-space-after-the-comma",
        "a-name-with-a-digit",
    ],
)
@pytest.mark.parametrize("trace_all_syscalls", [True, False])
def test_an_injection_into_an_excluded_syscall_is_refused_at_load(
    tmp_path, monkeypatch, trace_all_syscalls, excluded_syscalls, inject_errors, named
):
    entry = {
        "trace_all_syscalls": trace_all_syscalls,
        "excluded_syscalls": excluded_syscalls,
        "inject_errors": inject_errors,
    }

    with pytest.raises(
        ValidationError, match=f"inject_errors names {named}, which excluded_syscalls"
    ):
        _load_a_strace_entry(entry, tmp_path, monkeypatch)


@pytest.mark.parametrize("injected_set", ["accept", "%network", "/^conn", "all"])
def test_an_injection_is_checked_against_the_exclusion_by_plain_name(injected_set):
    config = StraceConfig(
        excluded_syscalls=["connect"], inject_errors=f"{injected_set}:error=EIO"
    )

    assert config.inject_errors == f"{injected_set}:error=EIO"


def test_excluded_syscalls_render_one_trace_qualifier(tmp_path, monkeypatch):
    config = StraceConfig(excluded_syscalls=["nanosleep", "gettimeofday"])

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f", "-e", "trace=!nanosleep,gettimeofday"]


@pytest.mark.parametrize(
    "excluded_syscalls, trace",
    [
        ([""], ["-e", "trace=all"]),
        (["", ""], ["-e", "trace=all"]),
        (["", "read", ""], ["-e", "trace=!read"]),
    ],
    ids=["one-empty-name", "two-empty-names", "a-name-between-empty-names"],
)
def test_an_empty_excluded_name_is_left_out_when_every_syscall_is_traced(
    tmp_path, monkeypatch, excluded_syscalls, trace
):
    config = StraceConfig(excluded_syscalls=excluded_syscalls)

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f"] + trace


@pytest.mark.parametrize(
    "excluded_syscalls, trace",
    [
        (["read"], ["-e", "trace=!read"]),
        ([""], ["-e", "trace=!"]),
        (["", ""], ["-e", "trace=!,"]),
    ],
    ids=["one-name", "one-empty-name", "two-empty-names"],
)
def test_the_exclusion_list_renders_as_given_when_not_every_syscall_is_traced(
    tmp_path, monkeypatch, excluded_syscalls, trace
):
    config = StraceConfig(trace_all_syscalls=False, excluded_syscalls=excluded_syscalls)

    options = _strace_options(config, tmp_path, monkeypatch)

    assert options == ["-tt", "-yy", "-f"] + trace


@pytest.mark.parametrize(
    "excluded_syscalls, class_fields",
    [
        (["openat"], ["trace_file_syscalls"]),
        (["connect"], ["trace_network_syscalls"]),
        (["openat"], ["trace_network_syscalls", "trace_file_syscalls"]),
        ([""], ["trace_file_syscalls"]),
    ],
    ids=["file", "network", "both-classes", "an-empty-name-and-file"],
)
def test_an_exclusion_beside_a_syscall_class_is_refused_at_load(
    tmp_path, monkeypatch, excluded_syscalls, class_fields
):
    entry = {
        "trace_all_syscalls": False,
        "excluded_syscalls": excluded_syscalls,
        **dict.fromkeys(class_fields, True),
    }
    refusal = f"excluded_syscalls cannot be combined with {' and '.join(class_fields)}"

    with pytest.raises(ValidationError, match=refusal) as error:
        _load_a_strace_entry(entry, tmp_path, monkeypatch)

    assert "strace cannot subtract syscalls from a class" in str(error.value)


def test_an_exclusion_beside_an_unread_syscall_class_loads():
    # The class fields are read only when trace_all_syscalls is False.
    config = StraceConfig(excluded_syscalls=["openat"], trace_file_syscalls=True)

    assert config.excluded_syscalls == ["openat"]


# One line per syscall the analyses look for, each after the prefix strace writes.
SYSCALL_LINES = [
    'execve("/usr/bin/server", ["server"], 0x7ffd0000 /* 3 vars */) = 0',
    'openat(AT_FDCWD, "/etc/missing", O_RDONLY) = -1 ENOENT (No such file or'
    " directory)",
    'read(3</etc/hosts>, "x", 1) = 1',
    'pread64(3</etc/hosts>, "x", 1, 0) = 1',
    'write(1</dev/null>, "x", 1) = 1',
    'sendto(4<UDP:[127.0.0.1:4443]>, "x", 1, 0, NULL, 0) = 1',
    "kill(4243, SIGTERM) = 0",
]
TRACED_SYSCALLS = ["execve", "openat", "read", "pread64", "write", "sendto", "kill"]
# One line for each name the summary's counts and the detailed file and network
# lists look for. No line's arguments hold another name followed by '(', so
# each line is counted or listed through its own name only.
NAMED_SYSCALL_LINES = [
    ("socket", "socket(AF_INET, SOCK_DGRAM, IPPROTO_IP) = 4"),
    ("connect", "connect(4, {sa_family=AF_INET, sin_port=4443}, 16) = 0"),
    ("bind", "bind(5, {sa_family=AF_INET, sin_port=4443}, 16) = 0"),
    ("listen", "listen(5, 128) = 0"),
    ("accept", "accept(5, NULL, NULL) = 6"),
    ("accept4", "accept4(5, NULL, NULL, SOCK_CLOEXEC) = 7"),
    ("send", 'send(6, "x", 1, 0) = 1'),
    ("sendto", 'sendto(4, "x", 1, 0, NULL, 0) = 1'),
    ("sendmsg", "sendmsg(4, {msg_name=NULL, msg_iovlen=1}, 0) = 1"),
    ("recv", 'recv(6, "x", 1, 0) = 1'),
    ("recvfrom", 'recvfrom(4, "x", 1, 0, NULL, NULL) = 1'),
    ("recvmsg", "recvmsg(4, {msg_name=NULL, msg_iovlen=1}, 0) = 1"),
    ("read", 'read(3, "x", 1) = 1'),
    ("write", 'write(1, "x", 1) = 1'),
    ("open", 'open("/etc/hosts", O_RDONLY) = 3'),
    ("openat", 'openat(AT_FDCWD, "/etc/hosts", O_RDONLY) = 3'),
    ("creat", 'creat("/tmp/out", 0644) = 8'),
    ("close", "close(3) = 0"),
    ("execve", 'execve("/usr/bin/server", ["server"], 0x7ffd0000 /* 3 vars */) = 0'),
    ("fork", "fork() = 4243"),
    ("clone", "clone(child_stack=NULL, flags=SIGCHLD) = 4244"),
    ("exit_group", "exit_group(0) = ?"),
    ("signal", "signal(SIGPIPE, SIG_IGN) = SIG_DFL"),
    ("kill", "kill(4243, SIGTERM) = 0"),
    ("rt_sigaction", "rt_sigaction(SIGTERM, {sa_handler=SIG_DFL}, NULL, 8) = 0"),
]
FILE_OPERATIONS = ["open", "openat", "creat"]
NETWORK_OPERATIONS = [
    "socket",
    "connect",
    "bind",
    "listen",
    "accept4",
    "sendto",
    "sendmsg",
    "recvfrom",
    "recvmsg",
]
# The prefix of each line for the flags that write one: -f's process id, then
# the time of the timestamp_format flag, then the instruction pointer of -i.
# When strace cannot read the instruction pointer, -i writes 16 or 8 question
# marks in its place.
LINE_PREFIXES = [
    ("4242  12:00:00.000001 ", "default-f-and-tt"),
    ("4242  1700000000.000001 ", "f-and-ttt"),
    ("4242  12:00:00 ", "f-and-t"),
    ("4242       0.000123 ", "f-and-r"),
    ("123456 12:00:00.000001 ", "six-digit-pid"),
    ("12:00:00.000001 ", "tt-without-f"),
    ("     0.000123 ", "r-without-f"),
    ("4242  ", "f-without-a-timestamp"),
    ("4242  12:00:00.000001 [00007f1234567890] ", "f-and-tt-and-i"),
    ("[00007f1234567890] ", "i-alone"),
    ("4242  12:00:00.000001 [????????????????] ", "f-and-tt-and-unread-i"),
    ("[????????] ", "unread-8-wide-i-alone"),
    ("", "no-prefix"),
]


def _strace_log(prefix, syscall_lines):
    """Return a strace log in which each of syscall_lines follows prefix."""
    lines = [prefix + line for line in syscall_lines]
    return "\n".join([*lines, f"{prefix}+++ exited with 0 +++", ""])


def _run_strace_step(config, tmp_path, monkeypatch, marker, log_text):
    """Set strace up for one service, then run its post-run step holding marker.

    The step runs under bash on a strace log holding log_text, with /app/logs
    pointed at a directory under tmp_path. Returns that directory.
    """
    env = StraceEnvironment(
        config,
        str(tmp_path),
        "execution_environment",
        "strace",
        EventManager(),
        target_platform="linux/arm64",
    )
    service = SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    [step] = [c for c in service.run_cmd["post_run_cmds"] if marker in c]
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / Path(LOG_FILE).name).write_text(log_text)
    result = subprocess.run(
        ["bash", "-c", step.replace("/app/logs", str(logs))],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return logs


def _section(lines, header):
    """Return the lines after header, up to the next empty line."""
    rest = lines[lines.index(header) + 1 :]
    return rest[: rest.index("")] if "" in rest else rest


def _count_after(lines, label):
    """Return the count on the line after label (wc -l pads it on some systems)."""
    return int(lines[lines.index(label) + 1].strip())


@pytest.mark.parametrize(
    "prefix", [prefix for prefix, _ in LINE_PREFIXES], ids=[i for _, i in LINE_PREFIXES]
)
def test_the_summary_counts_a_default_shaped_log(tmp_path, monkeypatch, prefix):
    logs = _run_strace_step(
        StraceConfig(),
        tmp_path,
        monkeypatch,
        "Top 20 System Calls",
        _strace_log(prefix, SYSCALL_LINES),
    )
    [summary] = logs.glob(f"{SERVICE}_strace_summary_*.txt")
    lines = summary.read_text().splitlines()

    top = [line.split() for line in _section(lines, "=== Top 20 System Calls ===")]
    errors = [line.split() for line in _section(lines, "Common errors found:")]
    assert sorted(name for _, name in top) == sorted(TRACED_SYSCALLS)
    assert {count for count, _ in top} == {"1"}
    assert _count_after(lines, "Network system calls:") == 1
    assert _count_after(lines, "File I/O operations:") == 3
    assert _count_after(lines, "Process lifecycle:") == 1
    assert _count_after(lines, "Signal handling:") == 1
    assert errors == [["1", "openat"]]


@pytest.mark.parametrize(
    "prefix", [prefix for prefix, _ in LINE_PREFIXES], ids=[i for _, i in LINE_PREFIXES]
)
def test_the_summary_counts_every_syscall_name_each_count_looks_for(
    tmp_path, monkeypatch, prefix
):
    log = _strace_log(prefix, [line for _, line in NAMED_SYSCALL_LINES])

    logs = _run_strace_step(
        StraceConfig(), tmp_path, monkeypatch, "Top 20 System Calls", log
    )
    [summary] = logs.glob(f"{SERVICE}_strace_summary_*.txt")
    lines = summary.read_text().splitlines()

    # socket, connect, bind, listen, accept, accept4, send, sendto, sendmsg,
    # recv, recvfrom and recvmsg.
    assert _count_after(lines, "Network system calls:") == 12
    # read, write, open, openat and close.
    assert _count_after(lines, "File I/O operations:") == 5
    # execve, fork, clone and exit_group.
    assert _count_after(lines, "Process lifecycle:") == 4
    # signal, kill and rt_sigaction.
    assert _count_after(lines, "Signal handling:") == 3


@pytest.mark.parametrize(
    "prefix", [prefix for prefix, _ in LINE_PREFIXES], ids=[i for _, i in LINE_PREFIXES]
)
def test_the_detailed_analysis_lists_a_default_shaped_logs_syscalls(
    tmp_path, monkeypatch, prefix
):
    config = StraceConfig(generate_detailed_analysis=True)
    log = _strace_log(prefix, [line for _, line in NAMED_SYSCALL_LINES])

    logs = _run_strace_step(
        config, tmp_path, monkeypatch, "All Unique System Calls", log
    )
    [detailed] = logs.glob(f"{SERVICE}_strace_detailed_*.txt")
    lines = detailed.read_text().splitlines()

    assert _section(lines, "=== All Unique System Calls ===") == sorted(
        name for name, _ in NAMED_SYSCALL_LINES
    )
    assert _section(lines, "=== File Operations ===") == [
        prefix + line for name, line in NAMED_SYSCALL_LINES if name in FILE_OPERATIONS
    ]
    assert _section(lines, "=== Network Operations ===") == [
        prefix + line
        for name, line in NAMED_SYSCALL_LINES
        if name in NETWORK_OPERATIONS
    ]

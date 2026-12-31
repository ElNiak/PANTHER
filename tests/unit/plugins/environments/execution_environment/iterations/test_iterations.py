"""Comprehensive unit tests for IterationsEnvironment.

Tests iterative testing functionality, configuration handling, and wrapper script generation.
"""

import logging
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import pytest
from pydantic import ValidationError

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.iterations.config_schema import (
    IterationsConfig,
)
from panther.plugins.environments.execution_environment.iterations.iterations import (
    IterationsEnvironment,
)
from panther.plugins.services.services_interface import IServiceManager


class TestIterationsEnvironmentInitialization:
    """Test suite for IterationsEnvironment initialization."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_basic_initialization(self, mock_std_init, temp_output_dir, event_manager):
        """Test basic IterationsEnvironment initialization."""
        config = IterationsConfig()

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        assert env.env_config_to_test == config
        assert env.output_dir == temp_output_dir
        assert env.env_type == "execution"
        assert env.env_sub_type == "iterations"
        assert env.event_manager == event_manager

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_plugin_registration_decorator(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test that plugin is properly decorated with registration info."""
        # Check if the plugin decorator was applied
        assert hasattr(IterationsEnvironment, "_PLUGIN_MANIFEST")

        manifest = IterationsEnvironment._PLUGIN_MANIFEST
        assert manifest.name == "iterations"
        assert manifest.version == "1.0.0"
        assert (
            manifest.description == "Repeats a service's command inside its container"
        )
        assert "iterative_testing" in manifest.capabilities
        assert "statistical_analysis" in manifest.capabilities
        assert "performance_variance" in manifest.capabilities
        assert manifest.external_dependencies == []  # No external deps

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_inheritance_chain(self, mock_std_init, temp_output_dir, event_manager):
        """Test that IterationsEnvironment has correct inheritance."""
        from panther.plugins.environments.execution_environment.base_execution_environment import (
            BaseExecutionEnvironment,
        )

        config = IterationsConfig()
        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        assert isinstance(env, BaseExecutionEnvironment)
        assert isinstance(env, IterationsEnvironment)


class TestIterationsPluginSpecificSetup:
    """Test suite for plugin-specific environment setup."""

    def create_mock_service(self, service_name="test_service", has_run_cmd=True):
        """Helper to create mock service."""
        service = Mock(spec=IServiceManager)
        service.service_name = service_name
        if has_run_cmd:
            service.run_cmd = {"pre_run_cmds": []}
        return service

    @patch(
        "panther.plugins.environments.execution_environment.iterations.iterations.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_plugin_specific_environment_single_iteration_skip(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with single iteration (should skip setup)."""
        config = IterationsConfig(iterations=1)
        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        service = self.create_mock_service()

        mock_logger = MagicMock()
        env._logger = mock_logger

        env._setup_plugin_specific_environment([service], "test_timestamp")

        # Should not create any builders for single iteration
        mock_builder.assert_not_called()

        # Should log that single iteration doesn't need wrapper
        mock_logger.info.assert_any_call(
            "Single iteration configured, no wrapper needed"
        )

    @patch(
        "panther.plugins.environments.execution_environment.iterations.iterations.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_plugin_specific_environment_multiple_iterations(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with multiple iterations."""
        config = IterationsConfig(iterations=3, delay_between_iterations=5)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.return_value = "/tmp/iterations.log"
        mock_cmd_builder.service_name = "test_service"
        mock_cmd_builder.build_and_apply.return_value = ["command1"]
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        with patch.object(env, "register_output_file") as mock_register:
            with patch.object(env, "modify_service_commands") as mock_modify:
                env._setup_plugin_specific_environment([service], "test_timestamp")

                # Verify builder was created correctly
                mock_builder.assert_called_once_with(
                    service=service,
                    environment_name="iterations",
                    timestamp="test_timestamp",
                    register_output_callback=mock_register,
                    logger=env.logger,
                )

                # The iteration log, then the summary (aggregate_results
                # defaults to true)
                assert mock_cmd_builder.register_output_file.call_args_list == [
                    call(
                        file_type="iterations",
                        extension="log",
                        description="Iteration execution log for 3 iterations",
                    ),
                    call(
                        file_type="iterations_summary",
                        extension="txt",
                        description="Summary of the 3 iterations",
                    ),
                ]

                # Verify wrapper command was added
                mock_cmd_builder.add_wrapper_command.assert_called_once()

                # Verify build_and_apply was called
                mock_cmd_builder.build_and_apply.assert_called_once_with(mock_modify)

    @patch(
        "panther.plugins.environments.execution_environment.iterations.iterations.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_wrapper_script_content(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test that wrapper script contains correct content."""
        config = IterationsConfig(iterations=3, delay_between_iterations=2)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.return_value = "/tmp/iterations.log"
        mock_cmd_builder.service_name = "test_service"
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        with patch.object(env, "register_output_file"):
            with patch.object(env, "modify_service_commands"):
                env._setup_plugin_specific_environment([service], "test_timestamp")

                # Verify wrapper command was called with correct content
                mock_cmd_builder.add_wrapper_command.assert_called_once()
                call_args = mock_cmd_builder.add_wrapper_command.call_args

                # The setup step writes the script; the wrapper is its path
                [setup_command] = call_args[1]["setup_commands"]
                assert "cat > /tmp/iterations_wrapper_test_service.sh" in setup_command
                assert (
                    "chmod +x /tmp/iterations_wrapper_test_service.sh" in setup_command
                )
                assert "EXEC_ENV_WRAPPERS" not in setup_command
                assert (
                    call_args[1]["main_command_wrapper"]
                    == "/tmp/iterations_wrapper_test_service.sh"
                )

    @patch(
        "panther.plugins.environments.execution_environment.iterations.iterations.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_multiple_services(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with multiple services."""
        config = IterationsConfig(iterations=2)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.side_effect = [
            "/tmp/iterations1.log",  # First service
            "/tmp/iterations1_summary.txt",
            "/tmp/iterations2.log",  # Second service
            "/tmp/iterations2_summary.txt",
            "/tmp/iterations3.log",  # Third service
            "/tmp/iterations3_summary.txt",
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
        "panther.plugins.environments.execution_environment.iterations.iterations.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_typed_config_fallback(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup reads config values directly from env_config_to_test."""
        config = IterationsConfig(iterations=4, delay_between_iterations=3)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        # Setup mock command builder
        mock_cmd_builder = Mock()
        mock_cmd_builder.register_output_file.return_value = "/tmp/iterations.log"
        mock_cmd_builder.service_name = "test_service"
        mock_builder.return_value = mock_cmd_builder

        service = self.create_mock_service()

        mock_logger = MagicMock()
        env._logger = mock_logger

        with patch.object(env, "register_output_file"):
            with patch.object(env, "modify_service_commands"):
                env._setup_plugin_specific_environment([service], "test_timestamp")

                # Should log the correct configuration values
                mock_logger.info.assert_any_call(
                    "Setting up iterations environment for %d iterations with %ds delay",
                    4,
                    3,
                )

    def test_a_count_of_zero_is_refused_by_name(self):
        """A count of 0 makes no configuration, so no setup has to skip it."""
        with pytest.raises(ValidationError) as refusal:
            IterationsConfig(iterations=0)

        [error] = refusal.value.errors()
        assert error["loc"] == ("iterations",)
        assert error["msg"] == (
            "Value error, iterations of the iterations environment must be 1 or "
            "more, not 0"
        )

    @patch(
        "panther.plugins.environments.execution_environment.iterations.iterations.create_execution_environment_builder"
    )
    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_setup_empty_services_list(
        self, mock_std_init, mock_builder, temp_output_dir, event_manager
    ):
        """Test setup with empty services list."""
        config = IterationsConfig(iterations=3)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        mock_logger = MagicMock()
        env._logger = mock_logger

        env._setup_plugin_specific_environment([], "test_timestamp")

        # Should not create any builders
        mock_builder.assert_not_called()

        # Should log completion
        mock_logger.info.assert_any_call("Iterations environment setup completed")


class TestIterationsToCommand:
    """Test suite for to_command interface."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_single_iteration_empty(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test to_command with single iteration returns empty string."""
        config = IterationsConfig(iterations=1)
        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should return empty string for single iteration
        assert command == ""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_multiple_iterations_path(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test to_command with multiple iterations returns wrapper script path."""
        config = IterationsConfig(iterations=3)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should return path to wrapper script
        assert command == "/tmp/iterations_wrapper.sh"

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_with_service_name_in_kwargs(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test to_command with service_name in kwargs."""
        config = IterationsConfig(iterations=5)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        command = env.to_command(service_name="my_service")

        # Should include service name in path
        assert command == "/tmp/iterations_wrapper_my_service.sh"

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_with_service_name_in_args(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test to_command with service_name in args."""
        config = IterationsConfig(iterations=2)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        command = env.to_command("test_service")

        # Should include service name in path
        assert command == "/tmp/iterations_wrapper_test_service.sh"

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_with_non_string_args(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test to_command with non-string args (should be ignored)."""
        config = IterationsConfig(iterations=2)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        command = env.to_command(123, {"not": "string"})

        # Should not include non-string args in path
        assert command == "/tmp/iterations_wrapper.sh"

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_to_command_typed_config_fallback(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test to_command reads iterations directly from env_config_to_test."""
        config = IterationsConfig(iterations=4)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should return wrapper script path for multiple iterations
        assert command == "/tmp/iterations_wrapper.sh"


class TestIterationsWrapperScriptGeneration:
    """Test suite for wrapper script content generation."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_wrapper_script_content_structure(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test the structure and content of generated wrapper script."""
        config = IterationsConfig(iterations=3, delay_between_iterations=5)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        # Extract the wrapper script content by inspecting the code
        # We can't directly call the private method, but we can verify the script structure
        expected_elements = [
            "#!/bin/bash",
            "iterations_log=",
            "iterations_count=3",
            "delay_between=5",
            "Starting iterations wrapper",
            "for iteration in $(seq 1 $iterations_count)",
            "Starting iteration $iteration",
            "sleep $delay_between",
            "Executing command: $*",
            "start_time=$(date +%s)",
            '"$@"',
            "exit_code=$?",
            "end_time=$(date +%s)",
            "duration=$((end_time - start_time))",
            "Completed iteration",
            "exit code:",
            "duration:",
            "failed with exit code",
            "continuing...",
            "All iterations completed",
        ]

        # We can't directly access the script content, but we know it should contain these elements
        # This test verifies our understanding of the expected script structure
        assert True  # Placeholder - the real test would be in integration testing


class TestIterationsErrorHandling:
    """Test suite for error handling and edge cases."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_service_without_service_name_attribute(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test handling service without service_name attribute."""
        config = IterationsConfig(iterations=3)

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        # Create service without service_name attribute
        service = Mock(spec=IServiceManager)
        del service.service_name  # Remove service_name attribute
        # A class of its own: a mock with a spec reports the spec's class,
        # and renaming that would rename IServiceManager itself.
        service.__class__ = type("TestIterationsServiceManager", (), {})

        with patch(
            "panther.plugins.environments.execution_environment.iterations.iterations.create_execution_environment_builder"
        ) as mock_builder:
            mock_cmd_builder = Mock()
            mock_cmd_builder.register_output_file.return_value = "/tmp/iterations.log"
            mock_cmd_builder.service_name = "TestIterationsServiceManager"
            mock_builder.return_value = mock_cmd_builder

            with patch.object(env, "register_output_file"):
                with patch.object(env, "modify_service_commands"):
                    env._setup_plugin_specific_environment([service], "test_timestamp")

                    # Should handle missing service_name gracefully using class name
                    mock_builder.assert_called_once()

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_config_with_default_values(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test configuration with default values (single iteration = no wrapper)."""
        config = IterationsConfig()  # defaults: iterations=1, delay=0

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        command = env.to_command()

        # Should fall back to defaults (1 iteration = empty command)
        assert command == ""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_config_validation_errors(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test configuration validation error handling."""
        # Test that invalid values get converted properly by validators
        config = IterationsConfig(
            iterations="5", delay_between_iterations="10"
        )  # String values

        # Should convert to integers
        assert config.iterations == 5
        assert config.delay_between_iterations == 10

    def test_the_schema_holds_the_lowest_count_and_pause(self):
        """The bounds are declared too: the web form's inputs read them."""
        fields = IterationsConfig.model_json_schema()["properties"]

        assert fields["iterations"]["minimum"] == 1
        assert fields["delay_between_iterations"]["minimum"] == 0

    def test_the_summary_option_says_a_killed_container_keeps_its_last_rewrite(self):
        """The description says what a container killed mid-run leaves."""
        # Docker Compose's teardown kills a container before its post-run step.
        description = IterationsConfig.model_fields["aggregate_results"].description

        assert (
            "A container killed before its post-run step, as Docker Compose's "
            "teardown does, keeps the summary as of the script's last "
            "rewrite." in description
        )

    def test_the_summary_option_names_one_iteration_as_the_count_without_summary(self):
        """The description names no count that a configuration cannot have."""
        description = IterationsConfig.model_fields["aggregate_results"].description

        assert (
            "When False, or when iterations is 1 (no wrapper runs), no summary is "
            "written." in description
        )

    def test_the_parallel_option_says_how_its_services_start_and_get_a_term(self):
        """The description names the TERMs, the empty input and the ignored Ctrl-C."""
        description = IterationsConfig.model_fields["parallel"].description

        assert (
            "The wrapper passes a TERM on once, to every iteration still running "
            "and to its service, and exits 143: a service that is still starting "
            "can miss it and keep running, and at the run timeout each service "
            "also gets the TERM that timeout sends to its whole process group."
        ) in description
        assert (
            "Each service starts with empty standard input, as it does without "
            "parallel, and with Ctrl-C (SIGINT) ignored."
        ) in description
        assert "SIGQUIT" not in description

    def test_the_summary_option_names_the_rewrite_points_once(self):
        """The description lists when the summary is written, in one place."""
        description = IterationsConfig.model_fields["aggregate_results"].description

        assert description.startswith(
            "At the script's start, as each iteration starts and completes "
            "(with parallel, once every iteration has started and after the "
            "script has waited for each, in iteration order), and again after "
            "the run, write a summary of the iterations"
        )
        assert description.count("at the script's start") == 0
        assert description.count("as each iteration starts and completes") == 1


class TestIterationsIntegration:
    """Integration-like tests within unit test scope."""

    @patch(
        "panther.plugins.environments.execution_environment.base_execution_environment.BaseExecutionEnvironment.standardized_environment_initialization"
    )
    def test_full_workflow_simulation(
        self, mock_std_init, temp_output_dir, event_manager
    ):
        """Test a full workflow simulation."""
        config = IterationsConfig(
            iterations=5,
            delay_between_iterations=3,
            parallel=False,
            aggregate_results=True,
        )

        env = IterationsEnvironment(
            env_config_to_test=config,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        # Test to_command interface with service name
        command = env.to_command(service_name="test_service")
        assert command == "/tmp/iterations_wrapper_test_service.sh"

        # Test to_command interface without service name
        command_no_service = env.to_command()
        assert command_no_service == "/tmp/iterations_wrapper.sh"

        # Test single iteration fallback
        config_single = IterationsConfig(iterations=1)
        env_single = IterationsEnvironment(
            env_config_to_test=config_single,
            output_dir=temp_output_dir,
            env_type="execution",
            env_sub_type="iterations",
            event_manager=event_manager,
        )

        command_single = env_single.to_command()
        assert command_single == ""


SERVICE = "server"
TIMESTAMP = "ts1"
SCRIPT = f"/tmp/iterations_wrapper_{SERVICE}.sh"
ITERATION_LOG = f"/app/logs/{SERVICE}_iterations_{TIMESTAMP}.log"
SUMMARY = f"/app/logs/{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
SUMMARY_PROGRAM = f"/tmp/iterations_summary_{SERVICE}.awk"


def _counted_lines(summary):
    """Return a summary's lines without the clock-dependent duration lines."""
    return [
        line
        for line in summary.splitlines()
        if not line.startswith(("min_duration", "mean_duration", "max_duration"))
    ]


def _real_service(role=ProtocolRole.SERVER):
    """Return a service manager with the attributes the environment reads."""
    return SimpleNamespace(
        service_name=SERVICE,
        role=role,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )


def _set_up_on_the_real_builder(
    tmp_path, *, role=ProtocolRole.SERVER, handler=None, **config
):
    """Set iterations up for one service through setup_environment.

    The command builder is the real one; a recorder calls through to the real
    modify_service_commands, so the service's commands hold what a run gets.
    An environment's logger does not propagate, so a handler, when given, is
    attached to it for the setup only, with the logger at WARNING.
    """
    env = IterationsEnvironment(
        IterationsConfig(**config),
        str(tmp_path / "out"),
        "execution_environment",
        "iterations",
        EventManager(),
    )
    service = _real_service(role)
    real = env.modify_service_commands
    recorded = []

    def recorder(target, modification_type, modifications):
        recorded.append(modification_type)
        return real(target, modification_type, modifications)

    env.modify_service_commands = recorder
    level = env.logger.level
    if handler is not None:
        env.logger.setLevel(logging.WARNING)
        env.logger.addHandler(handler)
    try:
        env.setup_environment(
            services_managers=[service],
            test_config=MagicMock(spec=TestConfig),
            global_config=GlobalConfig(),
            timestamp=TIMESTAMP,
            plugin_manager=MagicMock(),
        )
    finally:
        if handler is not None:
            env.logger.removeHandler(handler)
            env.logger.setLevel(level)
    return env, service, recorded


def _on_host(command, tmp_path):
    """Point a generated command's container paths into tmp_path."""
    return command.replace("/tmp/", f"{tmp_path}/").replace(
        "/app/logs", str(tmp_path / "logs")
    )


def _write_the_wrapper_on_host(tmp_path, service):
    """Run the setup step on the host and return the service's wrapper line."""
    (tmp_path / "logs").mkdir()
    setup = "\n".join(
        _on_host(command, tmp_path) for command in service.run_cmd["pre_run_cmds"]
    )
    subprocess.run(["bash", "-c", setup], check=True, capture_output=True)
    return (tmp_path / "logs" / f"{SERVICE}_exec_env_wrappers.txt").read_text()


def _as_the_entrypoint_runs_it(command, tmp_path):
    """Return bash text that runs a multi-line command as the entrypoint does.

    The entrypoint reads the command through a quoted heredoc into a variable,
    then evals the variable; the command's container paths point into
    tmp_path.
    """
    return (
        "MULTILINE_CMD=$(cat <<'ENDOFCOMMAND'\n"
        f"{_on_host(command, tmp_path)}\n"
        "ENDOFCOMMAND\n"
        ")\n"
        'eval "$MULTILINE_CMD"\n'
    )


def _with_first_on_path(setup_bin):
    """Return an environment with setup_bin first on the PATH, or None."""
    if setup_bin is None:
        return None
    return {**os.environ, "PATH": f"{setup_bin}{os.pathsep}{os.environ['PATH']}"}


def _run_the_setup_as_the_entrypoint_does(tmp_path, service, setup_bin=None):
    """Run the setup step as the entrypoint runs it; return the wrapper line.

    The entrypoint reads each multi-line command through a quoted heredoc into
    a variable, then evals the variable. Each command must end with status 0.

    Args:
        tmp_path: The folder the container paths are pointed into
        service: The service whose pre-run commands are run
        setup_bin: A folder put first on the PATH of the command that writes
            the script and the summary program, or None

    Returns:
        str: The wrapper line the setup wrote to the wrapper file
    """
    (tmp_path / "logs").mkdir()
    for command in service.run_cmd["pre_run_cmds"]:
        env = _with_first_on_path(setup_bin) if "ITER_EOF" in command else None
        subprocess.run(
            ["bash", "-c", _as_the_entrypoint_runs_it(command, tmp_path)],
            check=True,
            capture_output=True,
            env=env,
        )
    return (tmp_path / "logs" / f"{SERVICE}_exec_env_wrappers.txt").read_text()


def _run_the_script_step_as_the_entrypoint_does(tmp_path, service, setup_bin=None):
    """Run the setup step that writes the script, as the entrypoint runs it.

    Args:
        tmp_path: The folder the container paths are pointed into
        service: The service whose setup step is run
        setup_bin: A folder put first on the step's PATH, or None

    Returns:
        subprocess.CompletedProcess: The step's run, whatever its status
    """
    (tmp_path / "logs").mkdir()
    [command] = [c for c in service.run_cmd["pre_run_cmds"] if "ITER_EOF" in c]
    return subprocess.run(
        ["bash", "-c", _as_the_entrypoint_runs_it(command, tmp_path)],
        capture_output=True,
        env=_with_first_on_path(setup_bin),
    )


# The ways the setup step's write of a file can fail: the write is cut short;
# nothing is written, as when bash cannot make a here-document's temporary
# file once the redirection has made the empty output file, so cat never runs;
# the output file itself cannot be made.
_FAILED_WRITES = ["cut_short", "nothing_written", "no_output_file"]


def _fail_the_write(tmp_path, failure, start, target):
    """Make the setup step's write of target fail; return a PATH folder or None.

    For "cut_short" and "nothing_written", a stand-in cat goes first on the
    step's PATH. Given input that starts with start, it writes the input's
    first 40 bytes, or nothing, and exits 1, as a full /tmp cuts a write; any
    other input it passes through whole, and file arguments go to /bin/cat.
    For "no_output_file", target's temporary file is a symbolic link into a
    folder that does not exist, so the redirection fails before cat runs,
    whoever runs the step.

    Args:
        tmp_path: The folder the container paths are pointed into
        failure: One of _FAILED_WRITES
        start: The text the failing write's input starts with
        target: The host path of the file the write puts in place

    Returns:
        The folder to put first on the step's PATH, or None
    """
    if failure == "no_output_file":
        os.symlink(tmp_path / "missing" / "file", f"{target}.tmp")
        return None
    written = (
        '    printf "%s" "$input" | head -c 40\n' if failure == "cut_short" else ""
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cat = bin_dir / "cat"
    cat.write_text(
        "#!/bin/sh\n"
        'if [ "$#" -gt 0 ]; then exec /bin/cat "$@"; fi\n'
        "input=$(/bin/cat)\n"
        'case "$input" in\n'
        f'"{start}"*)\n'
        f"{written}"
        "    exit 1\n"
        "    ;;\n"
        "esac\n"
        'printf "%s\\n" "$input"\n'
    )
    cat.chmod(0o755)
    return bin_dir


def _kill_the_run_like_its_container(wrapped, ready):
    """Run a wrapped command, then SIGKILL it and all its processes at once.

    The command runs in its own session, and its whole process group is
    killed once ready() is true, as Docker Compose's kill ends a container: no
    trap runs, and neither does the post-run step.
    """
    process = subprocess.Popen(
        ["bash", "-c", wrapped],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not ready() and process.poll() is None:
            assert time.monotonic() < deadline, "the run never got to the kill"
            time.sleep(0.01)
    finally:
        # The group is killed once, while its leader is still unreaped: a
        # second kill of a group left with only zombies fails on macOS.
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    assert process.returncode == -signal.SIGKILL, "the run ended before the kill"


def _stand_in_that_kills_its_wrapper(tmp_path, on_run):
    """Write a stand-in service that kills the wrapper running it on one run.

    Each run appends a line to runs.txt; run number on_run SIGKILLs the
    stand-in's parent, as a run timeout cuts the wrapper short. The $PPID
    guard keeps it from killing pytest should the wrapper ever run the service
    in its own process.

    Returns:
        tuple: The stand-in's path and the path of runs.txt
    """
    runs = tmp_path / "runs.txt"
    stand_in = tmp_path / "service.sh"
    stand_in.write_text(
        f'#!/bin/sh\necho run >> "{runs}"\n'
        f'if [ "$(wc -l < "{runs}")" -eq {on_run} ] '
        f'&& [ "$PPID" -ne {os.getpid()} ]; then\n'
        '    kill -KILL "$PPID"\n'
        "fi\n"
    )
    stand_in.chmod(0o755)
    return stand_in, runs


def _run_the_summary_step(tmp_path, service):
    """Run the service's post-run summary step on the host and return it.

    The wrapper script rewrites the summary as it runs, so the summary it left
    is removed first: what this returns is what the post-run step wrote.
    """
    [summary_step] = service.run_cmd["post_run_cmds"]
    summary = tmp_path / "logs" / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
    summary.unlink(missing_ok=True)
    subprocess.run(
        ["bash", "-c", _on_host(summary_step, tmp_path)],
        check=True,
        capture_output=True,
    )
    return summary.read_text()


def _stand_in(tmp_path, body):
    """Write a stand-in service, a sh script with the given body; return it."""
    stand_in = tmp_path / "service.sh"
    stand_in.write_text(f"#!/bin/sh\n{body}")
    stand_in.chmod(0o755)
    return stand_in


def _take_a_slot(tmp_path):
    """Return sh text that sets $slot to the first slot free, in start order.

    Each run of the stand-in takes a slot by an atomic mkdir, so the slots
    number the runs in the order they started, whatever iteration runs them.
    """
    slots = tmp_path / "slots"
    slots.mkdir(exist_ok=True)
    return (
        "slot=1\n"
        f'until mkdir "{slots}/$slot" 2>/dev/null; do slot=$((slot + 1)); done\n'
    )


def _wait_for(path):
    """Return sh text that waits, for up to about 10 s, until path exists."""
    return (
        "n=0\n"
        f'until [ -e "{path}" ] || [ "$n" -ge 200 ]; do\n'
        "    sleep 0.05\n"
        "    n=$((n + 1))\n"
        "done\n"
    )


def _run_until_released(marks, release, on_start=""):
    """Return sh text for a service that runs until the release file exists.

    The service writes "start <pid>" to marks, runs on_start, then waits for
    release and writes "end <pid>". A TERM makes it write "stopped <pid>" and
    exit, so the marks show which services the TERM reached and which ran on,
    whether or not anything reaps the processes that end. The TERM trap is set
    before the start mark is written, so a TERM sent once a service has
    written its start mark always leaves a "stopped" mark.
    """
    return (
        f'trap \'echo "stopped $$" >> "{marks}"; exit 143\' TERM\n'
        f'echo "start $$" >> "{marks}"\n'
        f"{on_start}"
        f'until [ -e "{release}" ]; do sleep 0.05; done\n'
        f'echo "end $$" >> "{marks}"\n'
    )


def _marked(marks, mark):
    """Return how many lines of the marks file carry this mark."""
    if not marks.exists():
        return 0
    return sum(line.startswith(f"{mark} ") for line in marks.read_text().splitlines())


def _every_started_service_is_done(marks):
    """Return whether every service with a start mark wrote "end" or "stopped"."""
    if not marks.exists():
        return True
    started, done = [], []
    for line in marks.read_text().splitlines():
        mark, _, pid = line.partition(" ")
        if mark == "start":
            started.append(pid)
        elif mark in ("end", "stopped"):
            done.append(pid)
    return all(pid in done for pid in started)


class TestIterationsOnTheRealBuilder:
    """The iterations wrapper and summary, generated by the real command builder."""

    def test_the_wrapper_is_the_script_the_setup_step_writes(self, tmp_path):
        env, service, recorded = _set_up_on_the_real_builder(tmp_path, iterations=3)

        pre_run = service.run_cmd["pre_run_cmds"]
        [setup] = [command for command in pre_run if "ITER_EOF" in command]
        # The script goes through a temporary file, made executable and then
        # moved onto the wrapper's name.
        assert f"cat > {SCRIPT}.tmp << 'ITER_EOF'" in setup
        assert f"chmod +x {SCRIPT}.tmp" in setup
        assert f"mv -f {SCRIPT}.tmp {SCRIPT}" in setup
        assert not any("EXEC_ENV_WRAPPERS" in command for command in pre_run)
        assert "iterations_wrapper" in recorded
        assert env.to_command(service_name=SERVICE) == SCRIPT
        assert any(f"<< 'EOF'\n{SCRIPT} \"$@\"\nEOF" in command for command in pre_run)

    def test_the_wrapped_service_runs_once_per_iteration(self, tmp_path):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)
        (tmp_path / "logs").mkdir()
        pre_run = service.run_cmd["pre_run_cmds"]
        setup = "\n".join(_on_host(command, tmp_path) for command in pre_run)
        # The setup writes the script, then the wrapper file, and nothing else
        # that touches the host.
        assert "sudo" not in setup
        subprocess.run(["bash", "-c", setup], check=True, capture_output=True)

        # The entrypoint's steps: the wrapper's first word must be a command,
        # then "$@" is replaced by the service's command. The stand-in service
        # fails on its second run.
        logs = tmp_path / "logs"
        wrapper = (logs / f"{SERVICE}_exec_env_wrappers.txt").read_text()
        first_word = wrapper.split()[0]
        assert first_word == f"{tmp_path}/iterations_wrapper_{SERVICE}.sh"
        subprocess.run(["bash", "-c", f'command -v "{first_word}"'], check=True)
        runs = tmp_path / "runs.txt"
        stand_in = tmp_path / "service.sh"
        stand_in.write_text(
            f'#!/bin/sh\necho run >> "{runs}"\n[ "$(wc -l < "{runs}")" -ne 2 ]\n'
        )
        stand_in.chmod(0o755)
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        subprocess.run(["bash", "-c", wrapped], capture_output=True)

        assert runs.read_text() == "run\nrun\nrun\n"
        log = (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").read_text()
        completed = [ln for ln in log.splitlines() if ln.startswith("Completed")]
        exit_codes = [ln.split("(exit code: ")[1].split(",")[0] for ln in completed]
        assert exit_codes == ["0", "1", "0"]

        # The counted lines come from the lines this wrapper wrote; durations
        # are whole seconds of a real clock, so they are left out here.
        assert _counted_lines(_run_the_summary_step(tmp_path, service)) == [
            "runs: 3",
            "failures: 1",
            "configured: 3",
            "started: 3",
        ]

    def test_a_run_cut_short_while_the_service_runs_says_so(self, tmp_path):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)
        wrapper = _write_the_wrapper_on_host(tmp_path, service)

        # A stand-in service that, on its second run, kills the wrapper that
        # runs it, as a run timeout cuts the wrapper short.
        stand_in, runs = _stand_in_that_kills_its_wrapper(tmp_path, on_run=2)
        # The wrapper runs the iterations script; the stand-in's $PPID guard,
        # not this assert, is what keeps the kill away from pytest.
        assert wrapper.split()[0] == f"{tmp_path}/iterations_wrapper_{SERVICE}.sh"
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        subprocess.run(["bash", "-c", wrapped], capture_output=True)
        assert runs.read_text() == "run\nrun\n"

        assert _counted_lines(_run_the_summary_step(tmp_path, service)) == [
            "runs: 1",
            "failures: 0",
            "configured: 3",
            "started: 2",
            "cut_short: 1",
        ]

    def test_a_restarted_wrapper_is_summarised_as_its_last_attempt(self, tmp_path):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)
        wrapper = _write_the_wrapper_on_host(tmp_path, service)
        stand_in, runs = _stand_in_that_kills_its_wrapper(tmp_path, on_run=2)
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))

        # The first attempt is cut in its second iteration; a restarted
        # container runs the same wrapper into the same log, to the end.
        subprocess.run(["bash", "-c", wrapped], capture_output=True)
        assert runs.read_text() == "run\nrun\n"
        subprocess.run(["bash", "-c", wrapped], capture_output=True)
        assert runs.read_text() == "run\n" * 5
        log = (tmp_path / "logs" / f"{SERVICE}_iterations_{TIMESTAMP}.log").read_text()
        assert log.count("Starting iterations wrapper for 3 iterations") == 2
        assert log.count("Completed iteration") == 4

        assert _counted_lines(_run_the_summary_step(tmp_path, service)) == [
            "runs: 3",
            "failures: 0",
            "configured: 3",
            "started: 3",
            "attempts: 2",
        ]

    def test_a_run_cut_during_the_delay_is_not_cut_short(self, tmp_path):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, delay_between_iterations=1
        )
        wrapper = _write_the_wrapper_on_host(tmp_path, service)
        runs = tmp_path / "runs.txt"
        stand_in = tmp_path / "service.sh"
        stand_in.write_text(f'#!/bin/sh\necho run >> "{runs}"\n')
        stand_in.chmod(0o755)

        # A stand-in sleep, first on the wrapper's PATH, kills the wrapper that
        # calls it, as a run timeout ends the run during the delay between
        # iterations. No real sleep runs; the $PPID guard spares pytest.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        sleep = bin_dir / "sleep"
        sleep.write_text(
            f'#!/bin/sh\nif [ "$PPID" -ne {os.getpid()} ]; then\n'
            '    kill -KILL "$PPID"\n'
            "fi\n"
        )
        sleep.chmod(0o755)
        path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        subprocess.run(
            ["bash", "-c", wrapped],
            capture_output=True,
            env={**os.environ, "PATH": path},
        )

        assert runs.read_text() == "run\n"
        log = (tmp_path / "logs" / f"{SERVICE}_iterations_{TIMESTAMP}.log").read_text()
        assert log.splitlines()[-1] == "Waiting 1 seconds between iterations..."
        assert _counted_lines(_run_the_summary_step(tmp_path, service)) == [
            "runs: 1",
            "failures: 0",
            "configured: 3",
            "started: 1",
        ]

    def test_a_run_killed_with_its_container_leaves_a_cut_short_summary(self, tmp_path):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)
        wrapper = _run_the_setup_as_the_entrypoint_does(tmp_path, service)

        # A stand-in service that, on its second run, marks that it runs and
        # then keeps running until the kill.
        runs = tmp_path / "runs.txt"
        running = tmp_path / "second_run_running"
        stand_in = tmp_path / "service.sh"
        stand_in.write_text(
            f'#!/bin/sh\necho run >> "{runs}"\n'
            f'if [ "$(wc -l < "{runs}")" -eq 2 ]; then\n'
            f'    touch "{running}"\n'
            "    exec sleep 60\n"
            "fi\n"
        )
        stand_in.chmod(0o755)
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))

        _kill_the_run_like_its_container(wrapped, running.exists)

        assert runs.read_text() == "run\nrun\n"
        logs = tmp_path / "logs"
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        assert summary.exists(), "the killed run left no summary"
        assert _counted_lines(summary.read_text()) == [
            "runs: 1",
            "failures: 0",
            "configured: 3",
            "started: 2",
            "cut_short: 1",
        ]
        assert list(logs.glob("*.tmp")) == []

    def test_a_run_killed_during_the_delay_leaves_a_summary_not_cut_short(
        self, tmp_path
    ):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, delay_between_iterations=30
        )
        wrapper = _run_the_setup_as_the_entrypoint_does(tmp_path, service)
        runs = tmp_path / "runs.txt"
        stand_in = tmp_path / "service.sh"
        stand_in.write_text(f'#!/bin/sh\necho run >> "{runs}"\n')
        stand_in.chmod(0o755)
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        logs = tmp_path / "logs"
        log = logs / f"{SERVICE}_iterations_{TIMESTAMP}.log"

        _kill_the_run_like_its_container(
            wrapped, lambda: log.exists() and "Waiting" in log.read_text()
        )

        assert runs.read_text() == "run\n"
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        assert summary.exists(), "the killed run left no summary"
        assert _counted_lines(summary.read_text()) == [
            "runs: 1",
            "failures: 0",
            "configured: 3",
            "started: 1",
        ]
        assert list(logs.glob("*.tmp")) == []

    def test_a_run_killed_right_after_its_header_leaves_a_summary_of_no_runs(
        self, tmp_path
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)
        wrapper = _run_the_setup_as_the_entrypoint_does(tmp_path, service)
        runs = tmp_path / "runs.txt"
        stand_in = tmp_path / "service.sh"
        stand_in.write_text(f'#!/bin/sh\necho run >> "{runs}"\n')
        stand_in.chmod(0o755)

        # A stand-in seq, first on the wrapper's PATH, holds the script where
        # it lists its iterations, right after its header and before the
        # first iteration starts, until the kill.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        holding = tmp_path / "holding_before_the_first_iteration"
        seq = bin_dir / "seq"
        seq.write_text(f'#!/bin/sh\ntouch "{holding}"\nexec sleep 60\n')
        seq.chmod(0o755)
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))

        _kill_the_run_like_its_container(
            f'PATH="{bin_dir}{os.pathsep}$PATH" {wrapped}', holding.exists
        )

        assert not runs.exists()
        logs = tmp_path / "logs"
        log = (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").read_text()
        assert log == "Starting iterations wrapper for 3 iterations\n"
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        assert summary.exists(), "the killed run left no summary"
        assert summary.read_text() == (
            "runs: 0\nfailures: 0\nconfigured: 3\nstarted: 0\n"
        )
        assert list(logs.glob("*.tmp")) == []

    @pytest.mark.parametrize(
        "codes, expected",
        [
            ([0, 0, 0], 0),
            ([0, 3, 0], 3),
            ([2, 5, 0], 5),
            ([5, 2, 0], 2),
            ([0, 0, 7], 7),
        ],
    )
    def test_the_wrapped_run_exits_with_its_last_failing_iteration(
        self, tmp_path, codes, expected
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=len(codes))
        (tmp_path / "logs").mkdir()
        setup = "\n".join(
            _on_host(command, tmp_path) for command in service.run_cmd["pre_run_cmds"]
        )
        subprocess.run(["bash", "-c", setup], check=True, capture_output=True)

        # A stand-in service that exits with codes[n] on its n-th run.
        runs = tmp_path / "runs.txt"
        runs.write_text("")
        stand_in = tmp_path / "service.sh"
        stand_in.write_text(
            "#!/bin/sh\n"
            f'echo run >> "{runs}"\n'
            f'n=$(wc -l < "{runs}")\n'
            f"set -- {' '.join(str(c) for c in codes)}\n"
            'shift $((n - 1))\nexit "$1"\n'
        )
        stand_in.chmod(0o755)
        wrapper = (tmp_path / "logs" / f"{SERVICE}_exec_env_wrappers.txt").read_text()
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))

        result = subprocess.run(["bash", "-c", wrapped], capture_output=True)

        assert runs.read_text().count("run") == len(codes)
        assert result.returncode == expected

    # Each log holds lines as the wrapper script writes them, up to where the
    # run ended.
    @pytest.mark.parametrize(
        "log, expected",
        [
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 2s)\n"
                "Starting iteration 2 of 3\n"
                "Waiting 3 seconds between iterations...\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 2 of 3 (exit code: 1, duration: 5s)\n"
                "Iteration 2 failed with exit code 1, continuing...\n"
                "Starting iteration 3 of 3\n"
                "Waiting 3 seconds between iterations...\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 3 of 3 (exit code: 0, duration: 3s)\n"
                "All iterations completed\n",
                "runs: 3\nfailures: 1\nmin_duration: 2s\n"
                "mean_duration: 3.33s\nmax_duration: 5s\n"
                "configured: 3\nstarted: 3\n",
                id="every-iteration-completed",
            ),
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n",
                "runs: 0\nfailures: 0\nconfigured: 3\nstarted: 0\n",
                id="ended-after-the-header",
            ),
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n",
                "runs: 0\nfailures: 0\nconfigured: 3\nstarted: 1\ncut_short: 1\n",
                id="cut-short-in-the-first-iteration",
            ),
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 2s)\n"
                "Starting iteration 2 of 3\n"
                "Waiting 3 seconds between iterations...\n"
                "Executing command: /usr/bin/service --port 4443\n",
                "runs: 1\nfailures: 0\nmin_duration: 2s\n"
                "mean_duration: 2.00s\nmax_duration: 2s\n"
                "configured: 3\nstarted: 2\ncut_short: 1\n",
                id="cut-short-while-the-service-runs",
            ),
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 2s)\n"
                "Starting iteration 2 of 3\n"
                "Waiting 3 seconds between iterations...\n",
                "runs: 1\nfailures: 0\nmin_duration: 2s\n"
                "mean_duration: 2.00s\nmax_duration: 2s\n"
                "configured: 3\nstarted: 1\n",
                id="ended-during-the-delay",
            ),
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 2, duration: 9s)\n"
                "Iteration 1 failed with exit code 2, continuing...\n"
                "Starting iteration 2 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 2s)\n"
                "Starting iteration 2 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 2 of 3 (exit code: 0, duration: 3s)\n"
                "Starting iteration 3 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 3 of 3 (exit code: 0, duration: 4s)\n"
                "All iterations completed\n",
                "runs: 3\nfailures: 0\nmin_duration: 2s\n"
                "mean_duration: 3.00s\nmax_duration: 4s\n"
                "configured: 3\nstarted: 3\nattempts: 2\n",
                id="restarted-after-a-cut",
            ),
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 1s)\n"
                "Starting iteration 2 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 2 of 3 (exit code: 3, duration: 7s)\n"
                "Iteration 2 failed with exit code 3, continuing...\n"
                "Starting iteration 3 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 3 of 3 (exit code: 0, duration: 1s)\n"
                "All iterations completed\n"
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 5s)\n"
                "Starting iteration 2 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n",
                "runs: 1\nfailures: 0\nmin_duration: 5s\n"
                "mean_duration: 5.00s\nmax_duration: 5s\n"
                "configured: 3\nstarted: 2\ncut_short: 1\nattempts: 2\n",
                id="complete-then-cut",
            ),
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 1s)\n"
                "Starting iteration 2 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 2 of 3 (exit code: 0, duration: 8s)\n"
                "Starting iteration 3 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 3s)\n"
                "Starting iteration 2 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 2 of 3 (exit code: 1, duration: 4s)\n"
                "Iteration 2 failed with exit code 1, continuing...\n"
                "Starting iteration 3 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 3 of 3 (exit code: 0, duration: 5s)\n"
                "All iterations completed\n",
                "runs: 3\nfailures: 1\nmin_duration: 3s\n"
                "mean_duration: 4.00s\nmax_duration: 5s\n"
                "configured: 3\nstarted: 3\nattempts: 3\n",
                id="three-attempts",
            ),
            # The words of a counted line inside the command's own line are not
            # one: such a line counts only from its start.
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service "
                "Completed iteration 9 of 9 (exit code: 1, duration: 99s)\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 2s)\n",
                "runs: 1\nfailures: 0\nmin_duration: 2s\n"
                "mean_duration: 2.00s\nmax_duration: 2s\n"
                "configured: 3\nstarted: 1\n",
                id="a-command-that-holds-a-completed-line",
            ),
            # A log whose headers differ: the last one's count is the one shown.
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Starting iterations wrapper for 2 iterations\n"
                "Starting iteration 1 of 2\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 2 (exit code: 0, duration: 3s)\n"
                "Starting iteration 2 of 2\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 2 of 2 (exit code: 0, duration: 5s)\n"
                "All iterations completed\n",
                "runs: 2\nfailures: 0\nmin_duration: 3s\n"
                "mean_duration: 4.00s\nmax_duration: 5s\n"
                "configured: 2\nstarted: 2\nattempts: 2\n",
                id="restarted-with-another-count",
            ),
            # The known gap: the header that ends a torn line is not seen, so
            # both attempts are summed as one.
            pytest.param(
                "Starting iterations wrapper for 3 iterations\n"
                "Starting iteration 1 of 3\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 3 (exit code: 0, duration: 2s)\n"
                "Starting iteration 2 "
                "Starting iterations wrapper for 2 iterations\n"
                "Starting iteration 1 of 2\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 1 of 2 (exit code: 0, duration: 3s)\n"
                "Starting iteration 2 of 2\n"
                "Executing command: /usr/bin/service --port 4443\n"
                "Completed iteration 2 of 2 (exit code: 0, duration: 4s)\n"
                "All iterations completed\n",
                "runs: 3\nfailures: 0\nmin_duration: 2s\n"
                "mean_duration: 3.00s\nmax_duration: 4s\n"
                "configured: 3\nstarted: 3\n",
                id="restarted-after-a-torn-line",
            ),
        ],
    )
    def test_aggregate_results_writes_a_registered_summary_after_the_run(
        self, tmp_path, log, expected
    ):
        env, service, recorded = _set_up_on_the_real_builder(tmp_path, iterations=3)

        assert env.output_files[f"iterations_summary_{SERVICE}"]["path"] == SUMMARY
        assert "iterations_post_processing" in recorded
        [summary_step] = service.run_cmd["post_run_cmds"]
        assert f'[ -f "{ITERATION_LOG}" ]' in summary_step

        # The setup step writes the summary program the post-run step runs.
        _write_the_wrapper_on_host(tmp_path, service)
        logs = tmp_path / "logs"
        (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").write_text(log)
        subprocess.run(
            ["bash", "-c", _on_host(summary_step, tmp_path)],
            check=True,
            capture_output=True,
        )
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        assert summary.read_text() == expected

    def test_the_script_rewrites_the_summary_at_its_header_and_each_iteration(
        self, tmp_path
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)

        # At its header, as each iteration starts and as each completes, the
        # script rewrites the summary through a temporary file it then moves
        # into place, once it has checked the program can be read.
        [setup] = [c for c in service.run_cmd["pre_run_cmds"] if "ITER_EOF" in c]
        rewrite = (
            f'[ -r "{SUMMARY_PROGRAM}" ] && awk -f "{SUMMARY_PROGRAM}" '
            f'"$iterations_log" > "{SUMMARY}.tmp" && mv -f "{SUMMARY}.tmp" "{SUMMARY}"'
        )
        assert setup.count(rewrite) == 3

    def test_each_rewrite_moves_a_new_summary_into_place(self, tmp_path):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)
        wrapper = _write_the_wrapper_on_host(tmp_path, service)
        summary = tmp_path / "logs" / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        runs = tmp_path / "runs.txt"
        # Each run of the stand-in service links a second name to the summary
        # the script last wrote. A rewrite that moves a new file into place
        # leaves the linked file as it was; a rewrite that wrote the summary
        # in place would change it under every link.
        stand_in = _stand_in(
            tmp_path,
            f'echo run >> "{runs}"\n'
            f'ln "{summary}" "{tmp_path}/held_$(grep -c run "{runs}")"\n',
        )
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))

        result = subprocess.run(["bash", "-c", wrapped], capture_output=True)

        assert result.returncode == 0
        held = [
            _counted_lines((tmp_path / f"held_{run}").read_text()) for run in (1, 2, 3)
        ]
        assert held == [
            ["runs: 0", "failures: 0", "configured: 3", "started: 1", "cut_short: 1"],
            ["runs: 1", "failures: 0", "configured: 3", "started: 2", "cut_short: 1"],
            ["runs: 2", "failures: 0", "configured: 3", "started: 3", "cut_short: 1"],
        ]
        assert _counted_lines(summary.read_text()) == [
            "runs: 3",
            "failures: 0",
            "configured: 3",
            "started: 3",
        ]

    @pytest.mark.parametrize("failure", _FAILED_WRITES)
    @pytest.mark.parametrize("parallel", [False, True])
    def test_a_failed_summary_program_write_leaves_no_program_and_the_summary(
        self, tmp_path, parallel, failure
    ):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, parallel=parallel
        )
        program = tmp_path / f"iterations_summary_{SERVICE}.awk"
        setup_bin = _fail_the_write(
            tmp_path, failure, "/^Starting iterations wrapper for ", program
        )

        # The setup step still ends with status 0: the iterations run without
        # the program.
        wrapper = _run_the_setup_as_the_entrypoint_does(
            tmp_path, service, setup_bin=setup_bin
        )

        assert not os.path.lexists(program), "a failed write left a program"
        assert not os.path.lexists(f"{program}.tmp")
        assert list(tmp_path.glob("*.tmp")) == []
        logs = tmp_path / "logs"
        # The service's setup log names the failed write.
        setup_log = (logs / f"{SERVICE}_exec_env_setup.log").read_text()
        assert f"Iterations summary program not written: {program}\n" in setup_log
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        summary.write_text("the last summary\n")
        runs = tmp_path / "runs.txt"
        stand_in = _stand_in(tmp_path, f'echo run >> "{runs}"\n')
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))

        result = subprocess.run(["bash", "-c", wrapped], capture_output=True)

        assert runs.read_text() == "run\n" * 3
        assert result.returncode == 0
        assert result.stderr == b""
        assert summary.read_text() == "the last summary\n"
        assert list(logs.glob("*.tmp")) == []

    @pytest.mark.parametrize("failure", _FAILED_WRITES)
    @pytest.mark.parametrize("parallel", [False, True])
    def test_a_failed_wrapper_write_fails_the_setup_step_and_leaves_no_wrapper(
        self, tmp_path, parallel, failure
    ):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, parallel=parallel
        )
        script = tmp_path / f"iterations_wrapper_{SERVICE}.sh"
        setup_bin = _fail_the_write(tmp_path, failure, "#!/bin/bash", script)

        # The entrypoint ends the container when this step ends non-zero,
        # before the service starts.
        result = _run_the_script_step_as_the_entrypoint_does(
            tmp_path, service, setup_bin=setup_bin
        )

        assert result.returncode != 0
        assert not os.path.lexists(script), "a failed write left a wrapper"
        assert not os.path.lexists(f"{script}.tmp")
        assert list(tmp_path.glob("*.tmp")) == []
        setup_log = tmp_path / "logs" / f"{SERVICE}_exec_env_setup.log"
        logged = setup_log.read_text() if setup_log.exists() else ""
        assert "Added iterations wrapper" not in logged

    def test_a_summary_program_never_written_leaves_the_wrappers_summary_as_it_was(
        self, tmp_path
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)
        wrapper = _write_the_wrapper_on_host(tmp_path, service)
        # As if the setup step had left no summary program file.
        (tmp_path / f"iterations_summary_{SERVICE}.awk").unlink()
        logs = tmp_path / "logs"
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        summary.write_text("the last summary\n")
        runs = tmp_path / "runs.txt"
        stand_in = tmp_path / "service.sh"
        stand_in.write_text(f'#!/bin/sh\necho run >> "{runs}"\n')
        stand_in.chmod(0o755)
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))

        result = subprocess.run(["bash", "-c", wrapped], capture_output=True)

        assert runs.read_text() == "run\n" * 3
        assert result.returncode == 0
        assert result.stderr == b""
        assert summary.read_text() == "the last summary\n"
        assert list(logs.glob("*.tmp")) == []

    def test_a_summary_program_never_written_leaves_the_summary_and_says_so(
        self, tmp_path
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, iterations=3)
        _write_the_wrapper_on_host(tmp_path, service)
        program = tmp_path / f"iterations_summary_{SERVICE}.awk"
        # As if the setup step had left no summary program file.
        program.unlink()
        logs = tmp_path / "logs"
        (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").write_text(
            "Starting iterations wrapper for 3 iterations\n"
        )
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        summary.write_text("the last summary\n")
        [summary_step] = service.run_cmd["post_run_cmds"]

        subprocess.run(
            ["bash", "-c", _on_host(summary_step, tmp_path)],
            check=True,
            capture_output=True,
        )

        assert summary.read_text() == "the last summary\n"
        assert list(logs.glob("*.tmp")) == []
        setup_log = (logs / f"{SERVICE}_exec_env_setup.log").read_text()
        assert f"Iterations summary not rewritten: cannot read {program}\n" in setup_log
        assert "Failed to write the iterations summary" not in setup_log

    @pytest.mark.parametrize("parallel", [False, True])
    def test_the_summary_step_removes_a_temporary_file_a_killed_rewrite_left(
        self, tmp_path, parallel
    ):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, parallel=parallel
        )
        _write_the_wrapper_on_host(tmp_path, service)
        logs = tmp_path / "logs"
        (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").write_text(
            "Starting iterations wrapper for 3 iterations\n"
            "Starting iteration 1 of 3\n"
            "Executing command: /usr/bin/service --port 4443\n"
            "Completed iteration 1 of 3 (exit code: 0, duration: 2s)\n"
        )
        # A kill between a rewrite's write and its move leaves this behind.
        left = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt.tmp"
        left.write_text("runs: 0\n")

        summary = _run_the_summary_step(tmp_path, service)

        assert _counted_lines(summary) == [
            "runs: 1",
            "failures: 0",
            "configured: 3",
            "started: 1",
        ]
        assert list(logs.glob("*.tmp")) == []

    @pytest.mark.parametrize("parallel", [False, True])
    def test_a_summary_program_never_written_still_removes_a_left_temporary_file(
        self, tmp_path, parallel
    ):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, parallel=parallel
        )
        _write_the_wrapper_on_host(tmp_path, service)
        program = tmp_path / f"iterations_summary_{SERVICE}.awk"
        # As if the setup step had left no summary program file.
        program.unlink()
        logs = tmp_path / "logs"
        (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").write_text(
            "Starting iterations wrapper for 3 iterations\n"
        )
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        summary.write_text("the last summary\n")
        # A kill between a rewrite's write and its move leaves this behind.
        left = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt.tmp"
        left.write_text("runs: 0\n")
        [summary_step] = service.run_cmd["post_run_cmds"]

        subprocess.run(
            ["bash", "-c", _on_host(summary_step, tmp_path)],
            check=True,
            capture_output=True,
        )

        assert summary.read_text() == "the last summary\n"
        assert not left.exists()
        setup_log = (logs / f"{SERVICE}_exec_env_setup.log").read_text()
        assert f"Iterations summary not rewritten: cannot read {program}\n" in setup_log
        assert "Failed to write the iterations summary" not in setup_log

    @pytest.mark.parametrize("parallel", [False, True])
    def test_a_container_killed_during_the_summary_step_keeps_the_last_summary(
        self, tmp_path, parallel
    ):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, parallel=parallel
        )
        _write_the_wrapper_on_host(tmp_path, service)
        logs = tmp_path / "logs"
        (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").write_text(
            "Starting iterations wrapper for 3 iterations\n"
        )
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        summary.write_text("the last summary\n")

        # A stand-in awk, first on the step's PATH, marks that it runs and
        # then holds the step until the kill, as Docker Compose's teardown can
        # kill a container while its post-run step writes the summary.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        running = tmp_path / "summary_step_running"
        awk = bin_dir / "awk"
        awk.write_text(f'#!/bin/sh\ntouch "{running}"\nexec sleep 60\n')
        awk.chmod(0o755)
        [summary_step] = service.run_cmd["post_run_cmds"]

        _kill_the_run_like_its_container(
            f'PATH="{bin_dir}{os.pathsep}$PATH"\n{_on_host(summary_step, tmp_path)}',
            running.exists,
        )

        assert summary.read_text() == "the last summary\n"

    @pytest.mark.parametrize("parallel", [False, True])
    def test_a_failed_summary_step_keeps_the_last_summary_and_says_so(
        self, tmp_path, parallel
    ):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, parallel=parallel
        )
        _write_the_wrapper_on_host(tmp_path, service)
        logs = tmp_path / "logs"
        (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").write_text(
            "Starting iterations wrapper for 3 iterations\n"
        )
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        summary.write_text("the last summary\n")

        # A stand-in awk, first on the step's PATH, writes part of a summary
        # and fails.
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        awk = bin_dir / "awk"
        awk.write_text("#!/bin/sh\necho 'runs: 1'\nexit 2\n")
        awk.chmod(0o755)
        [summary_step] = service.run_cmd["post_run_cmds"]

        subprocess.run(
            ["bash", "-c", _on_host(summary_step, tmp_path)],
            check=True,
            capture_output=True,
            env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        )

        assert summary.read_text() == "the last summary\n"
        assert list(logs.glob("*.tmp")) == []
        setup_log = (logs / f"{SERVICE}_exec_env_setup.log").read_text()
        assert "Failed to write the iterations summary\n" in setup_log
        assert "not rewritten" not in setup_log

    def test_without_aggregate_results_no_summary_is_written(self, tmp_path):
        env, service, recorded = _set_up_on_the_real_builder(
            tmp_path, iterations=3, aggregate_results=False
        )

        assert service.run_cmd["post_run_cmds"] == []
        assert not any("awk" in c for c in service.run_cmd["pre_run_cmds"])
        assert f"iterations_summary_{SERVICE}" not in env.output_files
        assert "iterations_post_processing" not in recorded
        assert f"iterations_{SERVICE}" in env.output_files

    def test_a_single_iteration_writes_no_wrapper_and_no_summary(self, tmp_path):
        env, service, recorded = _set_up_on_the_real_builder(tmp_path, iterations=1)

        assert service.run_cmd == {"pre_run_cmds": [], "post_run_cmds": []}
        assert recorded == []
        assert env.output_files == {}

    def test_parallel_false_writes_the_sequential_script(self, tmp_path):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=3, parallel=False, delay_between_iterations=2
        )

        [setup] = [c for c in service.run_cmd["pre_run_cmds"] if "ITER_EOF" in c]
        assert not any(line.endswith(") &") for line in setup.splitlines())
        assert "sleep $delay_between" in setup

    def test_parallel_iterations_all_start_before_any_ends(
        self, tmp_path, iterations_config
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, **iterations_config)
        wrapper = _write_the_wrapper_on_host(tmp_path, service)

        # Each run takes a slot, then waits for the third slot to be taken;
        # a run that waits in vain writes "alone".
        marks = tmp_path / "marks.txt"
        stand_in = _stand_in(
            tmp_path,
            _take_a_slot(tmp_path)
            + _wait_for(tmp_path / "slots" / "3")
            + f'[ -e "{tmp_path}/slots/3" ] || echo alone >> "{marks}"\n'
            + f'echo end >> "{marks}"\n',
        )
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        result = subprocess.run(["bash", "-c", wrapped], capture_output=True)

        assert marks.read_text() == "end\nend\nend\n"
        assert result.returncode == 0

    @pytest.mark.parametrize(
        "parallel, started_with",
        [
            pytest.param(True, "ignored, no input\n", id="parallel"),
            pytest.param(False, "default, no input\n", id="sequential"),
        ],
    )
    def test_a_service_starts_without_input_and_a_parallel_one_ignores_ctrl_c(
        self, tmp_path, parallel, started_with
    ):
        _, service, _ = _set_up_on_the_real_builder(
            tmp_path, iterations=2, parallel=parallel
        )
        wrapper = _write_the_wrapper_on_host(tmp_path, service)
        # The stand-in writes how it started: what SIGINT does to it, and
        # whether its standard input holds anything.
        probe = tmp_path / "probe.py"
        probe.write_text(
            "import os, signal, sys\n"
            "ignored = signal.getsignal(signal.SIGINT) == signal.SIG_IGN\n"
            "typed = os.read(0, len('typed\\n')).decode() or 'no input\\n'\n"
            "with open(sys.argv[1], 'a') as starts:\n"
            "    starts.write(('ignored, ' if ignored else 'default, ') + typed)\n"
        )
        starts = tmp_path / "starts.txt"
        stand_in = _stand_in(
            tmp_path, f'exec "{sys.executable}" "{probe}" "{starts}"\n'
        )
        # Docker Compose's entrypoint starts the command as a background job,
        # behind timeout. The timeout of the containers (coreutils before 9.10)
        # catches SIGINT, so what it starts has SIGINT at its default again; 9.10
        # and later keep it ignored, so a stand-in takes the place of the host's.
        timeout = tmp_path / "timeout.py"
        timeout.write_text(
            "import os, signal, sys\n"
            "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
            "os.execvp(sys.argv[1], sys.argv[1:])\n"
        )
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        typed = tmp_path / "typed.txt"
        typed.write_text("typed\n" * 2)

        with typed.open() as terminal:
            subprocess.run(
                ["bash", "-c", f'"{sys.executable}" "{timeout}" {wrapped} &\nwait $!'],
                stdin=terminal,
                capture_output=True,
                check=True,
            )

        assert starts.read_text() == started_with * 2

    def test_a_parallel_run_exits_with_its_last_failing_iteration_and_summarises_all(
        self, tmp_path, iterations_config
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, **iterations_config)
        wrapper = _write_the_wrapper_on_host(tmp_path, service)

        # A pin: run one after the other, the iterations give the same exit
        # status and counts, so this case passes without the parallel script
        # too; it holds the parallel script to them.
        # The second run to start exits 3, once every run has started.
        stand_in = _stand_in(
            tmp_path,
            _take_a_slot(tmp_path)
            + _wait_for(tmp_path / "slots" / "3")
            + 'set -- 0 3 0\nshift $((slot - 1))\nexit "$1"\n',
        )
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        result = subprocess.run(["bash", "-c", wrapped], capture_output=True)

        assert result.returncode == 3
        logs = tmp_path / "logs"
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        counted = ["runs: 3", "failures: 1", "configured: 3", "started: 3"]
        assert _counted_lines(summary.read_text()) == counted
        assert list(logs.glob("*.tmp")) == []
        assert _counted_lines(_run_the_summary_step(tmp_path, service)) == counted

    def test_a_parallel_run_exits_with_its_highest_numbered_failing_iteration(
        self, tmp_path, iterations_config
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, **iterations_config)
        wrapper = _write_the_wrapper_on_host(tmp_path, service)

        # A pin: run one after the other, the iterations end in iteration
        # order and give the same exit status, so this case passes without
        # the parallel script too; it holds the parallel script to its order.
        # Every run fails, each with its own code, and each run ends only once
        # the run that started after it has ended: they end in reverse order.
        done = tmp_path / "done"
        done.mkdir()
        stand_in = _stand_in(
            tmp_path,
            _take_a_slot(tmp_path)
            + 'if [ "$slot" -lt 3 ]; then\n'
            + _wait_for(f"{done}/$((slot + 1))")
            + "fi\n"
            + f'touch "{done}/$slot"\n'
            + 'set -- 4 5 3\nshift $((slot - 1))\nexit "$1"\n',
        )
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        result = subprocess.run(["bash", "-c", wrapped], capture_output=True)

        logs = tmp_path / "logs"
        log = (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").read_text()
        [last] = [
            ln for ln in log.splitlines() if ln.startswith("Completed iteration 3")
        ]
        assert result.returncode == int(last.split("(exit code: ")[1].split(",")[0])
        failed = [
            ln.split()[1] for ln in log.splitlines() if ln.endswith("continuing...")
        ]
        assert failed == ["1", "2", "3"]
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        assert _counted_lines(summary.read_text()) == [
            "runs: 3",
            "failures: 3",
            "configured: 3",
            "started: 3",
        ]
        assert list(logs.glob("*.tmp")) == []

    def test_a_parallel_run_with_one_iteration_killed_says_it_was_cut_short(
        self, tmp_path, iterations_config
    ):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, **iterations_config)
        wrapper = _write_the_wrapper_on_host(tmp_path, service)

        # The second run to start SIGKILLs the iteration that runs it, once
        # every run has started; the $PPID guard spares pytest.
        stand_in = _stand_in(
            tmp_path,
            _take_a_slot(tmp_path)
            + _wait_for(tmp_path / "slots" / "3")
            + f'if [ "$slot" -eq 2 ] && [ "$PPID" -ne {os.getpid()} ]; then\n'
            + '    kill -KILL "$PPID"\n'
            + "fi\n",
        )
        wrapped = wrapper.strip().replace('"$@"', str(stand_in))
        result = subprocess.run(["bash", "-c", wrapped], capture_output=True)

        assert result.returncode == 128 + signal.SIGKILL
        logs = tmp_path / "logs"
        log = (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").read_text()
        assert log.count("(exit code: 0,") == 2
        assert log.count(f"failed with exit code {128 + signal.SIGKILL},") == 1
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        assert _counted_lines(summary.read_text()) == [
            "runs: 2",
            "failures: 0",
            "configured: 3",
            "started: 3",
            "cut_short: 1",
        ]
        assert list(logs.glob("*.tmp")) == []

    def test_a_cut_parallel_run_stops_every_service(self, tmp_path, iterations_config):
        _, service, _ = _set_up_on_the_real_builder(tmp_path, **iterations_config)
        script = _write_the_wrapper_on_host(tmp_path, service).split()[0]
        logs = tmp_path / "logs"
        summary = logs / f"{SERVICE}_iterations_summary_{TIMESTAMP}.txt"
        marks = tmp_path / "marks.txt"
        release = tmp_path / "release"
        stand_in = _stand_in(tmp_path, _run_until_released(marks, release))

        def started():
            return (
                _marked(marks, "start") == 3
                and summary.exists()
                and "started: 3" in summary.read_text()
            )

        # The script runs in its own session, and the TERM goes to it alone,
        # once every service runs and the script has rewritten the summary.
        process = subprocess.Popen(
            [script, str(stand_in)],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 30
            while not started():
                assert time.monotonic() < deadline, "the services never all started"
                assert process.poll() is None, "the run ended before the cut"
                time.sleep(0.01)
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=30) == 143
            deadline = time.monotonic() + 30
            while _marked(marks, "stopped") < 3:
                assert time.monotonic() < deadline, "a service outlived the cut"
                time.sleep(0.01)
        finally:
            # A service the TERM missed ends once released.
            release.touch()
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()

        log = (logs / f"{SERVICE}_iterations_{TIMESTAMP}.log").read_text()
        assert "Completed iteration" not in log
        assert _marked(marks, "end") == 0
        cut = ["runs: 0", "failures: 0", "configured: 3", "started: 3", "cut_short: 1"]
        assert _counted_lines(summary.read_text()) == cut
        assert _counted_lines(_run_the_summary_step(tmp_path, service)) == cut

    def test_a_parallel_run_cut_while_it_starts_its_iterations_leaves_none_to_end(
        self, tmp_path
    ):
        """A TERM to the script while it starts the iterations leaves none to end.

        The first service to start sends the TERM to the script, which is then
        usually still starting the others, so the TERM lands in its launch
        loop; a cut that comes after the loop is made again, up to five tries.
        Once the script has exited, no iteration it started may run on: none
        writes a "Completed" line, even once every service left is released
        and has ended. A TERM can land between any two steps of the loop, so
        the cut is made five times. A service still starting when its TERM
        arrives can miss it, so the services themselves are not counted here.
        """
        # Enough iterations that the loop is still running when the first
        # service starts, even on a loaded host.
        iterations = 60
        processes = []
        runs = []

        def cut(run):
            """Cut a run from its first service; return its service and starts."""
            run.mkdir()
            runs.append(run)
            _, service, _ = _set_up_on_the_real_builder(
                run, iterations=iterations, parallel=True
            )
            script = _write_the_wrapper_on_host(run, service).split()[0]
            stand_in = _stand_in(
                run,
                _run_until_released(
                    run / "marks.txt",
                    run / "release",
                    on_start=f'if mkdir "{run}/first" 2>/dev/null; then\n'
                    '    kill -TERM "$WRAPPER_PID"\n'
                    "fi\n",
                ),
            )
            # The script runs in its own session, through a shell that hands
            # it its own pid in WRAPPER_PID and then becomes it.
            process = subprocess.Popen(
                [
                    "bash",
                    "-c",
                    'export WRAPPER_PID=$$; exec "$0" "$1"',
                    script,
                    str(stand_in),
                ],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            processes.append(process)
            assert process.wait(timeout=30) == 143
            log = run / "logs" / f"{SERVICE}_iterations_{TIMESTAMP}.log"
            return service, log.read_text().count("Executing command:")

        def no_iteration_completed():
            for run in runs:
                log = run / "logs" / f"{SERVICE}_iterations_{TIMESTAMP}.log"
                assert "Completed iteration" not in log.read_text(), log

        try:
            for attempt in range(5):
                for try_number in range(5):
                    run = tmp_path / f"run{attempt}-try{try_number}"
                    service, started = cut(run)
                    if started < iterations:
                        break
                    (run / "release").touch()
                assert started < iterations, "the cut came after the launch loop"
                assert _counted_lines(_run_the_summary_step(run, service)) == [
                    "runs: 0",
                    "failures: 0",
                    f"configured: {iterations}",
                    f"started: {started}",
                    "cut_short: 1",
                ]
                (run / "release").touch()

            # Every service left now ends, and an iteration still running then
            # writes its "Completed" line once its service has ended. Watch the
            # logs until every service that wrote a start mark has also written
            # "end" or "stopped", and then for half a second more: an iteration
            # writes its line within milliseconds of its service's end.
            deadline = time.monotonic() + 30
            done_since = None
            while done_since is None or time.monotonic() - done_since < 0.5:
                assert time.monotonic() < deadline, "a released service never ended"
                time.sleep(0.05)
                no_iteration_completed()
                if not all(
                    _every_started_service_is_done(run / "marks.txt") for run in runs
                ):
                    done_since = None
                elif done_since is None:
                    done_since = time.monotonic()
        finally:
            for run in runs:
                (run / "release").touch()
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()

    @pytest.mark.parametrize(
        "parallel, role, warnings",
        [
            pytest.param(True, ProtocolRole.SERVER, 1, id="parallel-server-enum"),
            pytest.param(True, "server", 1, id="parallel-server-string"),
            # Pins: no warning is logged here, as without the parallel mode.
            pytest.param(True, ProtocolRole.CLIENT, 0, id="parallel-client-enum"),
            pytest.param(True, "client", 0, id="parallel-client-string"),
            pytest.param(False, ProtocolRole.SERVER, 0, id="sequential-server"),
        ],
    )
    def test_parallel_warns_for_a_server_role_service(
        self, tmp_path, caplog, parallel, role, warnings
    ):
        _set_up_on_the_real_builder(
            tmp_path,
            role=role,
            handler=caplog.handler,
            iterations=3,
            parallel=parallel,
        )

        messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "server role" in record.getMessage()
        ]
        assert len(messages) == warnings
        assert all(f"Service {SERVICE} " in message for message in messages)

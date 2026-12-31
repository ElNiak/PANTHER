"""Integration tests to validate environment refactoring maintains functionality.

This test suite ensures that the refactoring of environment architectures:
1. Maintains all existing functionality
2. Does not introduce regressions
3. Preserves performance characteristics
4. Validates new base classes work correctly

CRITICAL: These tests must pass both before AND after refactoring.
"""

import gc
import os
import threading
import time
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from panther.core.exceptions.fast_fail import DockerComposeException
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    BackgroundServiceMonitor,
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (  # noqa: E501
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.mixins.subprocess_executor import (  # noqa: E501
    CommandResult,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)


class TestEnvironmentRefactoringValidation:
    """Test suite to validate environment refactoring maintains functionality."""

    @pytest.fixture
    def mock_event_manager(self):
        """Create a mock event manager."""
        return Mock()

    @pytest.fixture
    def base_env_config(self):
        """Create base environment configuration."""
        config = Mock()
        config.type = "docker_compose"
        config.enable_background_monitoring = True
        config.monitoring_interval_seconds = 0.1
        config.failure_threshold_count = 2
        config.allow_partial_deployment = False
        config.critical_services = []
        return config

    def test_docker_compose_environment_instantiation(
        self, base_env_config, mock_event_manager, tmp_path
    ):
        """Test that DockerComposeEnvironment can be instantiated correctly."""
        env = DockerComposeEnvironment(
            env_config_to_test=base_env_config,
            output_dir=str(tmp_path),
            env_type="network_environment",
            env_sub_type="docker_compose",
            event_manager=mock_event_manager,
        )

        assert env is not None
        assert env.env_type == "network_environment"
        assert env.env_sub_type == "docker_compose"
        assert hasattr(env, "logger")

    def test_localhost_environment_instantiation(
        self, base_env_config, mock_event_manager, tmp_path
    ):
        """Test that LocalhostSingleContainerEnvironment can be instantiated."""
        base_env_config.type = "localhost_single_container"

        env = LocalhostSingleContainerEnvironment(
            env_config_to_test=base_env_config,
            output_dir=str(tmp_path),
            env_type="network_environment",
            env_sub_type="localhost_single_container",
            event_manager=mock_event_manager,
        )

        assert env is not None
        assert env.env_type == "network_environment"
        assert env.env_sub_type == "localhost_single_container"
        assert hasattr(env, "logger")

    def test_shadow_ns_environment_instantiation(
        self, base_env_config, mock_event_manager, tmp_path
    ):
        """Test that ShadowNsEnvironment can be instantiated correctly."""
        base_env_config.type = "shadow_ns"

        env = ShadowNsEnvironment(
            env_config_to_test=base_env_config,
            output_dir=str(tmp_path),
            env_type="network_environment",
            env_sub_type="shadow_ns",
            event_manager=mock_event_manager,
        )

        assert env is not None
        assert env.env_type == "network_environment"
        assert env.env_sub_type == "shadow_ns"
        assert hasattr(env, "logger")

    def test_monitor_classes_have_consistent_interface(self):
        """Test that all monitor classes have consistent interfaces."""
        # These are the core methods that should exist on all monitors
        required_methods = [
            "start_monitoring",
            "stop_monitoring",
            "_monitor_loop",
            "_check_health",
        ]

        # Test BackgroundServiceMonitor
        mock_env = Mock()
        mock_config = Mock()
        mock_config.monitoring_interval_seconds = 0.1
        mock_config.failure_threshold_count = 2

        monitor = BackgroundServiceMonitor(mock_env, ["service1"], mock_config)

        for method in required_methods:
            assert hasattr(
                monitor, method
            ), f"BackgroundServiceMonitor missing {method}"
            assert callable(getattr(monitor, method)), f"{method} is not callable"

    def test_network_resolver_imports(self):
        """Test that all network resolvers can be imported without errors."""
        try:
            from panther.plugins.environments.network_environment.docker_compose.docker_network_resolver import (  # noqa: E501
                DockerComposeNetworkResolver,
            )
            from panther.plugins.environments.network_environment.localhost_single_container.localhost_network_resolver import (  # noqa: E501
                LocalhostNetworkResolver,
            )
            from panther.plugins.environments.network_environment.shadow_ns.shadow_network_resolver import (  # noqa: E501
                ShadowNetworkResolver,
            )

            # Basic instantiation test
            assert DockerComposeNetworkResolver is not None
            assert LocalhostNetworkResolver is not None
            assert ShadowNetworkResolver is not None

        except ImportError as e:
            pytest.fail(f"Failed to import network resolvers: {e}")

    def test_template_files_exist(self):
        """Test that every template an environment renders exists.

        It also checks that the two templates no environment renders stay
        deleted, and that the folders they were in still exist.
        """
        base_path = (
            Path(__file__).parent.parent.parent.parent
            / "panther"
            / "plugins"
            / "environments"
            / "network_environment"
        )

        # The templates each environment passes to generate_from_template.
        rendered_templates = [
            base_path / "docker_compose" / "templates" / "docker-compose.yml.jinja",
            base_path / "docker_compose" / "templates" / "entrypoint.sh.jinja",
            base_path / "localhost_single_container" / "templates" / "run.sh.jinja",
            base_path
            / "localhost_single_container"
            / "templates"
            / "Dockerfile.experience.jinja",
            base_path / "shadow_ns" / "templates" / "shadow-template.jinja",
            base_path / "shadow_ns" / "templates" / "Dockerfile.experience.jinja",
        ]

        for template in rendered_templates:
            assert template.is_file(), f"Rendered template {template} is missing"

        # Templates no environment renders, deleted; none may come back.
        deleted_templates = [
            base_path / "docker_compose" / "templates" / "Dockerfile.jinja",
            base_path / "docker_compose" / "templates" / "entrypoint_build.sh.jinja",
        ]

        for template in deleted_templates:
            assert template.parent.is_dir(), f"{template.parent} is missing"
            assert not template.exists(), f"Unrendered template {template} is back"

    def test_monitor_performance_baseline(self):
        """Test monitor thread performance baseline."""
        mock_env = Mock()
        mock_env.logger = Mock()
        mock_env._is_service_ready = Mock(return_value=True)

        mock_config = Mock()
        mock_config.monitoring_interval_seconds = 0.01  # Fast monitoring
        mock_config.failure_threshold_count = 2
        mock_config.critical_services = []
        mock_config.allow_partial_deployment = False

        services = [f"service_{i}" for i in range(10)]  # 10 services
        monitor = BackgroundServiceMonitor(mock_env, services, mock_config)

        # Measure startup time
        start_time = time.time()
        monitor.start_monitoring()
        startup_time = time.time() - start_time

        # Should start quickly
        assert (
            startup_time < 0.1
        ), f"Monitor startup took {startup_time:.3f}s, expected <0.1s"

        # Let it run for a bit
        time.sleep(0.1)

        # Measure shutdown time
        start_time = time.time()
        monitor.stop_monitoring()
        shutdown_time = time.time() - start_time

        # Should stop quickly
        assert (
            shutdown_time < 0.2
        ), f"Monitor shutdown took {shutdown_time:.3f}s, expected <0.2s"

    def test_memory_usage_stability(self):
        """Test that a stopped monitor leaves neither its thread nor itself."""
        mock_env = Mock()
        mock_env.logger = Mock()

        mock_config = Mock()
        mock_config.monitoring_interval_seconds = 0.001
        mock_config.failure_threshold_count = 2
        mock_config.critical_services = []
        mock_config.allow_partial_deployment = False

        monitors, threads = [], []
        for _ in range(5):
            monitor = BackgroundServiceMonitor(mock_env, ["service1"], mock_config)
            monitor.start_monitoring()
            threads.append(monitor.monitor_thread)
            monitors.append(weakref.ref(monitor))
            monitor.stop_monitoring()
            del monitor

        deadline = time.monotonic() + 60
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        assert [thread for thread in threads if thread.is_alive()] == []
        del thread, threads
        gc.collect()
        assert [monitor() for monitor in monitors] == [None] * 5

    def test_exception_handling_resilience(self):
        """Test that environments handle exceptions gracefully."""
        mock_env = Mock()
        mock_env.logger = Mock()
        mock_env._is_service_ready = Mock(side_effect=Exception("Test exception"))

        mock_config = Mock()
        mock_config.monitoring_interval_seconds = 0.01
        mock_config.failure_threshold_count = 2
        mock_config.critical_services = []
        mock_config.allow_partial_deployment = False

        monitor = BackgroundServiceMonitor(mock_env, ["service1"], mock_config)
        monitor.start_monitoring()

        # Let it run with exceptions
        time.sleep(0.05)

        # Should still be running despite exceptions
        assert monitor.monitoring_active is True
        assert monitor.monitor_thread.is_alive()

        monitor.stop_monitoring()

    def test_thread_safety_validation(self):
        """Test thread safety under concurrent access."""
        mock_env = Mock()
        mock_env.logger = Mock()
        mock_env._is_service_ready = Mock(return_value=True)

        mock_config = Mock()
        mock_config.monitoring_interval_seconds = 0.001
        mock_config.failure_threshold_count = 2
        mock_config.critical_services = []
        mock_config.allow_partial_deployment = False

        monitor = BackgroundServiceMonitor(
            mock_env, ["service1", "service2"], mock_config
        )
        monitor.start_monitoring()

        # Simulate concurrent access from multiple threads
        def concurrent_access():
            for _ in range(50):
                _ = monitor.service_states.copy()
                _ = monitor.failure_counts.copy()
                time.sleep(0.001)

        threads = [threading.Thread(target=concurrent_access) for _ in range(3)]

        for t in threads:
            t.start()

        time.sleep(0.1)  # Let monitoring run concurrently

        for t in threads:
            t.join(timeout=1.0)
            assert not t.is_alive(), "Thread did not complete (possible deadlock)"

        monitor.stop_monitoring()

    def test_configuration_parameter_validation(self):
        """Test that configuration parameters are properly validated."""
        mock_env = Mock()
        mock_env.logger = Mock()

        # Test with invalid monitoring interval
        invalid_config = Mock()
        invalid_config.monitoring_interval_seconds = -1  # Invalid
        invalid_config.failure_threshold_count = 2
        invalid_config.critical_services = []
        invalid_config.allow_partial_deployment = False

        # Should handle invalid config gracefully
        monitor = BackgroundServiceMonitor(mock_env, ["service1"], invalid_config)
        # The monitor should either fix the invalid value or handle it gracefully
        assert hasattr(monitor, "config")


class TestEnvironmentConsistency:
    """Test suite to validate consistency across environment types."""

    def test_all_environments_have_required_methods(self):
        """Test that all environment classes have required methods."""
        required_methods = [
            "prepare_environment",
            "deploy_services",
            "_teardown_environment",
            "collect_outputs",
        ]

        environment_classes = [
            DockerComposeEnvironment,
            LocalhostSingleContainerEnvironment,
            ShadowNsEnvironment,
        ]

        for env_class in environment_classes:
            for method in required_methods:
                assert hasattr(
                    env_class, method
                ), f"{env_class.__name__} missing {method}"

    def test_environment_inheritance_consistency(self):
        """Test that environments follow consistent inheritance patterns."""
        from panther.plugins.environments.network_environment.base_network_environment import (  # noqa: E501
            BaseNetworkEnvironment,
        )

        environment_classes = [
            DockerComposeEnvironment,
            LocalhostSingleContainerEnvironment,
            ShadowNsEnvironment,
        ]

        for env_class in environment_classes:
            assert issubclass(
                env_class, BaseNetworkEnvironment
            ), f"{env_class.__name__} should inherit from BaseNetworkEnvironment"

    def test_output_patterns_consistency(self, tmp_path):
        """Test that all environments implement output patterns correctly."""
        mock_config = Mock()
        mock_event_manager = Mock()

        environments = [
            DockerComposeEnvironment(
                mock_config,
                str(tmp_path),
                "network_environment",
                "docker_compose",
                mock_event_manager,
            ),
            LocalhostSingleContainerEnvironment(
                mock_config,
                str(tmp_path),
                "network_environment",
                "localhost_single_container",
                mock_event_manager,
            ),
            ShadowNsEnvironment(
                mock_config,
                str(tmp_path),
                "network_environment",
                "shadow_ns",
                mock_event_manager,
            ),
        ]

        for env in environments:
            # All environments should have output pattern methods
            assert hasattr(env, "get_output_patterns") or hasattr(
                env, "collect_outputs"
            )

            # Should have consistent output directory structure
            assert hasattr(env, "output_dir")
            assert env.output_dir is not None


class TestEnvironmentIntegration:
    """Integration tests for complete environment workflows."""

    def test_environment_lifecycle_docker_compose(self, tmp_path):
        """The run's services go up once and down again, under one project."""
        mock_event_manager = Mock()
        env = DockerComposeEnvironment(
            env_config_to_test=DockerComposeConfig(network_name="lifecycle"),
            output_dir=str(tmp_path),
            env_type="network_environment",
            env_sub_type="docker_compose",
            event_manager=mock_event_manager,
        )
        docker_calls = []

        def record_command(command, **_):
            docker_calls.append(command[1:])

        def record_docker_command(docker_args, **_):
            docker_calls.append(list(docker_args))
            return CommandResult(0, "", "", 0.0, docker_args)

        # Mock external dependencies
        env.execute_with_logging = record_command
        env.execute_docker_command = record_docker_command

        env.initialize(None, tmp_path, mock_event_manager, None)
        env.services_managers = []
        env.prepare_environment()
        env.services_managers = [
            SimpleNamespace(service_name="server", environments={})
        ]
        env.launch_environment_services()
        launched = len(docker_calls)
        env.rendered_services_network_config_file_path.touch()
        env._teardown_environment()

        verbs = [
            next(word for word in call if word in ("up", "down", "kill"))
            for call in docker_calls
            if call[0] == "compose"
        ]
        assert verbs == ["down", "up", "kill", "down"]
        assert "up" in docker_calls[launched - 1]
        assert isinstance(env.collect_outputs(), dict)

    def test_error_propagation_consistency(self, tmp_path, monkeypatch):
        """A docker command that fails raises the same error from each environment."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text("#!/bin/sh\necho no such image >&2\nexit 3\n")
        (bin_dir / "docker").chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)

        for env_class, name in (
            (DockerComposeEnvironment, "docker_compose"),
            (LocalhostSingleContainerEnvironment, "localhost_single_container"),
            (ShadowNsEnvironment, "shadow_ns"),
        ):
            env = env_class(Mock(), str(tmp_path), "network_environment", name, Mock())

            with pytest.raises(DockerComposeException) as raised:
                env.execute_with_logging(
                    ["docker", "run", "missing:latest"],
                    str(tmp_path / f"{name}.out"),
                    str(tmp_path / f"{name}.err"),
                )

            assert raised.value.context["returncode"] == 3
            assert (tmp_path / f"{name}.err").read_text() == "no such image\n"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

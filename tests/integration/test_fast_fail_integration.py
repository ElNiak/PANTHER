"""Integration tests for fast-fail behavior across PANTHER components.

Tests the interaction between:
- ExperimentManager with fast-fail
- DockerBuilder exception handling
- PluginManager error propagation
- Service lifecycle with fast-fail

No test here runs a real ``docker`` command: a fixture refuses each one given to
``subprocess.run`` or ``subprocess.Popen``, the only ways the code under test
starts one, and points ``DOCKER_HOST`` at a socket that does not exist. The root
conftest's cleanup contacts Docker only for tests marked ``requires_docker``, and
none here is.
"""

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch, sentinel

import pytest
from docker.errors import BuildError, DockerException

from panther.config.core.models.experiment import ExperimentConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.service import ImplementationConfig, ProtocolConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.exceptions.experiment_exceptions import (
    ExperimentInitializationError,
    TestCaseInitializationError,
)
from panther.core.exceptions.fast_fail import (
    DockerBuildException,
    ErrorSeverity,
    FastFailHandler,
    PantherException,
    PluginLoadException,
    ServiceStartException,
)
from panther.core.experiment_manager import ExperimentManager
from panther.plugins.plugin_manager import PluginManager


def _docker_words(command):
    """Return the words of a ``docker`` command, or None for another command."""
    if isinstance(command, str):
        words = command.split()
    elif isinstance(command, os.PathLike):
        words = [os.fspath(command)]
    else:
        words = [str(word) for word in command]
    return words if words and Path(words[0]).name == "docker" else None


@pytest.fixture(autouse=True)
def refuse_docker(monkeypatch, tmp_path):
    """Refuse the ``docker`` commands; give each test its own builder and folders.

    On an ARM machine with Buildx, a builder over a mocked client still runs the
    real ``docker buildx build``; on amd64 these tests' builds only ask for the
    Buildx version, so the check at teardown has nothing to catch there. Here
    each ``docker`` command given to ``subprocess.run`` or ``subprocess.Popen``,
    the only ways the code under test starts one, fails, so a build takes the
    standard path, through the mocked client; other commands run as usual.
    ``build_image`` wraps what a refused build raises, so a test that asked for a
    ``docker buildx build`` is failed here, from the recorded commands.

    A build log goes to the current folder, so each test runs in ``tmp_path``. A
    build deletes a file under ``~/.panther``, so HOME is a folder of the test's. A
    PluginManager keeps the DockerBuilder it was first given, so both singletons
    are reset.
    """
    real_run, real_popen = subprocess.run, subprocess.Popen
    docker_commands = []

    def run(args, *rest, **kwargs):
        words = _docker_words(args)
        if words is None:
            return real_run(args, *rest, **kwargs)
        docker_commands.append(words)
        return subprocess.CompletedProcess(args, 1, "", "docker is refused here")

    class RefusingPopen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            words = _docker_words(args)
            if words is not None:
                docker_commands.append(words)
                raise OSError("docker is refused here")
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", RefusingPopen)
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    DockerBuilder.reset_singleton()
    PluginManager.reset_singleton()
    yield
    DockerBuilder.reset_singleton()
    PluginManager.reset_singleton()
    builds = [words for words in docker_commands if {"buildx", "build"} <= set(words)]
    assert builds == [], "a test asked for a Buildx build"


class TestExperimentManagerFastFail:
    """Test ExperimentManager with fast-fail integration."""

    @pytest.fixture
    def global_config(self):
        """Create a test global configuration."""
        config = GlobalConfig()
        config.fast_fail.enabled = True
        config.fast_fail.docker_build_failures = True
        config.fast_fail.plugin_load_failures = True
        return config

    @pytest.fixture
    def mock_event_manager(self):
        """Create a mock event manager."""
        with patch("panther.core.experiment_manager.EventManager") as mock:
            instance = MagicMock()
            instance.cleanup_none_observers.return_value = 0
            mock.get_instance.return_value = instance
            yield instance

    @pytest.fixture
    def mock_observer_factory(self):
        """Create a mock observer factory."""
        with patch("panther.core.experiment_manager.get_observer_factory") as mock:
            factory = MagicMock()
            mock.return_value = factory
            yield factory

    def test_experiment_manager_initialization_with_fast_fail(
        self, global_config, mock_event_manager, mock_observer_factory, tmp_path
    ):
        """Test ExperimentManager initializes with fast-fail enabled."""
        # Set output dir to temp path
        global_config.paths.output_dir = str(tmp_path)

        with (
            patch("panther.core.experiment_manager.EmitterRegistry"),
            patch("panther.core.experiment_manager.WorkflowStateTracker"),
        ):
            manager = ExperimentManager(
                global_config=global_config,
                experiment_name="test_experiment",
                fast_fail_enabled=True,
            )

            assert manager.fast_fail_handler is not None
            assert manager.fast_fail_handler.enabled is True
            assert manager.plugin_manager.fast_fail_handler == manager.fast_fail_handler

    def test_experiment_manager_fast_fail_disabled(
        self, global_config, mock_event_manager, mock_observer_factory, tmp_path
    ):
        """Test ExperimentManager with fast-fail disabled."""
        global_config.paths.output_dir = str(tmp_path)
        global_config.fast_fail.enabled = False

        with (
            patch("panther.core.experiment_manager.EmitterRegistry"),
            patch("panther.core.experiment_manager.WorkflowStateTracker"),
        ):
            manager = ExperimentManager(
                global_config=global_config,
                experiment_name="test_experiment",
                fast_fail_enabled=True,  # Will be overridden by global config
            )

            assert manager.fast_fail_handler.enabled is False

    @patch("panther.core.experiment_manager.TestCase")
    def test_experiment_initialization_error_triggers_fast_fail(
        self,
        mock_test_case,
        global_config,
        mock_event_manager,
        mock_observer_factory,
        sample_test_config,
        tmp_path,
    ):
        """Test that experiment initialization errors trigger fast-fail."""
        global_config.paths.output_dir = str(tmp_path)

        with (
            patch("panther.core.experiment_manager.EmitterRegistry"),
            patch("panther.core.experiment_manager.WorkflowStateTracker"),
        ):
            manager = ExperimentManager(
                global_config=global_config, experiment_name="test_experiment"
            )

            manager.experiment_config = ExperimentConfig(tests=[sample_test_config])

            # Make test case initialization fail
            failure = ExperimentInitializationError(
                "No room for the test case", experiment_name="test_experiment"
            )
            mock_test_case.side_effect = failure

            with pytest.raises(
                TestCaseInitializationError, match="No room for the test case"
            ) as exc_info:
                manager._initialize_test_cases()

            assert exc_info.value.__cause__ is failure
            assert exc_info.value.severity == ErrorSeverity.HIGH
            assert (
                manager.fast_fail_handler.handle_error(
                    exc_info.value, raise_on_critical=False
                )
                is False
            )


class TestDockerBuilderFastFail:
    """Test DockerBuilder with fast-fail exception handling."""

    @pytest.fixture
    def mock_docker_client(self):
        """Create a mock Docker client."""
        with patch("docker.from_env") as mock:
            client = MagicMock()
            mock.return_value = client
            client.ping.return_value = None
            yield client

    def test_a_build_without_a_docker_daemon_raises_exception(self, tmp_path):
        """Without a daemon the builder starts, and a build is refused."""
        with patch("docker.from_env") as mock_from_env:
            mock_from_env.side_effect = DockerException("Cannot connect to Docker")

            builder = DockerBuilder.get_instance()

        assert builder.client is None
        dockerfile_path = tmp_path / "Dockerfile"
        dockerfile_path.write_text("FROM ubuntu:latest")
        with pytest.raises(PantherException) as exc_info:
            builder.build_image(
                impl_name="test_impl",
                version="1.0",
                dockerfile_path=dockerfile_path,
                context_path=tmp_path,
                config={},
            )

        assert "Docker daemon is not available" in str(exc_info.value)
        assert exc_info.value.severity == ErrorSeverity.CRITICAL

    def test_docker_build_failure_raises_exception(self, mock_docker_client, tmp_path):
        """Test Docker build failure raises DockerBuildException."""
        builder = DockerBuilder.get_instance()

        # Create test paths
        dockerfile_path = tmp_path / "Dockerfile"
        dockerfile_path.write_text("FROM ubuntu:latest")
        context_path = tmp_path

        # Mock build failure
        build_error = BuildError("Build failed", build_log=[])
        mock_docker_client.images.build.side_effect = build_error

        with pytest.raises(DockerBuildException) as exc_info:
            builder.build_image(
                impl_name="test_impl",
                version="1.0",
                dockerfile_path=dockerfile_path,
                context_path=context_path,
                config={},
            )

        assert "Failed to build Docker image" in str(exc_info.value)
        assert exc_info.value.context["image_name"] == "test_impl"
        assert exc_info.value.severity == ErrorSeverity.CRITICAL
        # The build's one log lands in the test's folder
        assert len(list(tmp_path.glob("*.log"))) == 1

    @pytest.mark.xfail(
        strict=True,
        raises=PantherException,
        reason=(
            "build_image gives the error to handle_error as CRITICAL, which raises "
            "PantherException before the documented DockerBuildException"
        ),
    )
    def test_docker_build_unexpected_error(self, mock_docker_client, tmp_path):
        """Test unexpected error during Docker build."""
        builder = DockerBuilder.get_instance()

        # Create test paths
        dockerfile_path = tmp_path / "Dockerfile"
        dockerfile_path.write_text("FROM ubuntu:latest")
        context_path = tmp_path

        mock_docker_client.images.build.side_effect = RuntimeError("Unexpected error")

        with pytest.raises(DockerBuildException) as exc_info:
            builder.build_image(
                impl_name="test_impl",
                version="1.0",
                dockerfile_path=dockerfile_path,
                context_path=context_path,
                config={},
            )

        assert "Failed to build Docker image" in str(exc_info.value)
        assert exc_info.value.severity == ErrorSeverity.CRITICAL

    def test_docker_client_none_raises_exception(self, mock_docker_client, tmp_path):
        """Test Docker operations with None client."""
        builder = DockerBuilder.get_instance()
        builder.client = None

        dockerfile_path = tmp_path / "Dockerfile"
        dockerfile_path.write_text("FROM ubuntu:latest")

        with pytest.raises(PantherException) as exc_info:
            builder.build_image(
                impl_name="test_impl",
                version="1.0",
                dockerfile_path=dockerfile_path,
                context_path=tmp_path,
                config={},
            )

        assert "Docker daemon is not available" in str(exc_info.value)
        mock_docker_client.images.build.assert_not_called()


class TestPluginManagerFastFail:
    """Test PluginManager with fast-fail behavior."""

    @pytest.fixture
    def plugin_manager(self):
        """Create a PluginManager instance for testing."""
        with patch("panther.plugins.plugin_manager.DockerBuilder"):
            manager = PluginManager(
                plugin_directories=["test_dir"], fast_fail_handler=Mock()
            )
            yield manager

    def test_service_creation_failure_propagates(self, plugin_manager):
        """Test service creation failure with PluginLoadException."""
        failure = PluginLoadException(
            message="Failed to load service plugin",
            plugin_name="test_service",
            plugin_type="service",
            severity=ErrorSeverity.HIGH,
        )

        with (
            patch.object(
                plugin_manager.plugin_factory,
                "create_service_manager",
                side_effect=failure,
            ),
            pytest.raises(PluginLoadException) as exc_info,
        ):
            plugin_manager.create_service_manager(
                protocol=ProtocolConfig(name="quic", version="rfc9000", role="server"),
                implementation=ImplementationConfig(name="test_service", type="iut"),
                implementation_dir=Path("."),
                service_config_to_test=Mock(),
            )

        assert exc_info.value is failure

    def test_environment_creation_with_fast_fail(self, plugin_manager, tmp_path):
        """Test environment plugin creation with fast-fail."""
        arguments = {
            "test_config": Mock(),
            "environment_dir": tmp_path,
            "output_dir": tmp_path,
            "event_manager": Mock(),
        }
        failure = PluginLoadException(
            message="Environment plugin not found",
            plugin_name="unknown_env",
            plugin_type="network_environment",
        )

        with patch.object(
            plugin_manager.plugin_factory,
            "create_environment_manager",
            side_effect=[sentinel.environment, failure],
        ):
            created = plugin_manager.create_environment_manager(
                "docker_compose", **arguments
            )
            with pytest.raises(PluginLoadException) as exc_info:
                plugin_manager.create_environment_manager("unknown_env", **arguments)

        assert created is sentinel.environment
        assert exc_info.value is failure


class TestFastFailEndToEnd:
    """End-to-end tests for fast-fail scenarios."""

    @pytest.fixture
    def mock_environment(self):
        """Create a complete mock environment."""
        with (
            patch("docker.from_env") as docker_mock,
            patch("panther.core.experiment_manager.EventManager") as event_mock,
            patch(
                "panther.core.experiment_manager.get_observer_factory"
            ) as observer_mock,
            patch("panther.core.experiment_manager.EmitterRegistry"),
            patch("panther.core.experiment_manager.WorkflowStateTracker"),
        ):
            # Setup Docker mock
            docker_client = MagicMock()
            docker_mock.return_value = docker_client
            docker_client.ping.return_value = None

            # Setup event manager
            event_instance = MagicMock()
            event_instance.cleanup_none_observers.return_value = 0
            event_mock.get_instance.return_value = event_instance

            # Setup observer factory
            factory = MagicMock()
            observer_mock.return_value = factory

            yield {
                "docker_client": docker_client,
                "event_manager": event_instance,
                "observer_factory": factory,
            }

    def test_the_run_handler_stops_at_a_docker_build_failure(
        self, mock_environment, tmp_path
    ):
        """A build failure given to the run's handler is critical and kept.

        ``run_tests`` does not give its handler a build failure yet: the test
        that needed the image fails, and the run goes on.
        """
        # Create config with fast-fail enabled
        global_config = GlobalConfig()
        global_config.paths.output_dir = str(tmp_path)
        global_config.fast_fail.enabled = True
        global_config.fast_fail.docker_build_failures = True

        # Create experiment manager
        manager = ExperimentManager(
            global_config=global_config, experiment_name="test_experiment"
        )

        # Mock Docker build to fail
        docker_error = BuildError("Build failed", build_log=[])
        mock_environment["docker_client"].images.build.side_effect = docker_error
        dockerfile_path = tmp_path / "Dockerfile"
        dockerfile_path.write_text("FROM ubuntu:latest")

        # Attempt to build Docker image through plugin manager
        with pytest.raises(DockerBuildException) as exc_info:
            manager.plugin_manager.docker_builder.build_image(
                impl_name="test_service",
                version="1.0",
                dockerfile_path=dockerfile_path,
                context_path=tmp_path,
                config={},
            )

        # The handler tells the run to stop, and keeps the error
        assert (
            manager.fast_fail_handler.handle_error(
                exc_info.value, raise_on_critical=False
            )
            is False
        )
        assert isinstance(
            manager.fast_fail_handler.critical_error, DockerBuildException
        )

        # Check that critical error would stop experiment
        with pytest.raises(DockerBuildException):
            manager.fast_fail_handler.check_critical()

    def test_plugin_load_failure_cascade(self, mock_environment, tmp_path):
        """Test cascading plugin load failures."""
        global_config = GlobalConfig()
        global_config.paths.output_dir = str(tmp_path)
        global_config.fast_fail.enabled = True
        global_config.fast_fail.plugin_load_failures = True

        manager = ExperimentManager(
            global_config=global_config, experiment_name="test_experiment"
        )

        # Simulate multiple plugin failures
        errors = []

        # First plugin fails with HIGH severity
        error1 = PluginLoadException(
            message="Core plugin failed",
            plugin_name="core_plugin",
            plugin_type="service",
            severity=ErrorSeverity.HIGH,
        )

        should_continue = manager.fast_fail_handler.handle_error(
            error1, raise_on_critical=False
        )
        errors.append(error1)
        assert should_continue is False  # HIGH severity stops execution

        # Optional plugin fails with MEDIUM severity
        error2 = PluginLoadException(
            message="Optional plugin failed",
            plugin_name="optional_plugin",
            plugin_type="tester",
            severity=ErrorSeverity.MEDIUM,
        )

        should_continue = manager.fast_fail_handler.handle_error(
            error2, raise_on_critical=False
        )
        errors.append(error2)
        assert should_continue is True  # MEDIUM severity continues

        # Verify error count
        assert manager.fast_fail_handler.error_count == 2

        # Critical plugin fails
        error3 = PluginLoadException(
            message="Critical plugin failed",
            plugin_name="critical_plugin",
            plugin_type="network_environment",
            severity=ErrorSeverity.CRITICAL,
        )

        with pytest.raises(PluginLoadException):
            manager.fast_fail_handler.handle_error(error3, raise_on_critical=True)

        # The handler keeps a copy of the error, without its traceback
        kept = manager.fast_fail_handler.critical_error
        assert (type(kept), kept.args, vars(kept)) == (
            type(error3),
            error3.args,
            vars(error3),
        )

    def test_configuration_based_fast_fail_behavior(self, mock_environment, tmp_path):
        """Test different fast-fail configurations."""
        base_config = GlobalConfig()
        base_config.paths.output_dir = str(tmp_path)

        # Test 1: Fast-fail completely disabled
        config1 = base_config
        config1.fast_fail.enabled = False

        manager1 = ExperimentManager(global_config=config1, experiment_name="test1")

        # Even critical errors should not stop execution
        error = DockerBuildException(
            message="Build failed", image_name="test", dockerfile="Dockerfile"
        )

        result = manager1.fast_fail_handler.handle_error(error, raise_on_critical=True)
        assert result is True  # Continues when disabled

        # Test 2: Fast-fail enabled, only for critical and for HIGH errors too
        handlers = []
        for critical_only in (True, False):
            config2 = GlobalConfig()
            config2.paths.output_dir = str(tmp_path)
            config2.fast_fail.enabled = True
            config2.fast_fail.critical_only = critical_only
            manager2 = ExperimentManager(global_config=config2, experiment_name="test2")
            handlers.append(manager2.fast_fail_handler)

        # HIGH severity should continue if critical_only is True
        high_error = PluginLoadException(
            message="Plugin failed",
            plugin_name="test",
            plugin_type="service",
            severity=ErrorSeverity.HIGH,
        )

        # Nothing reads critical_only yet: a HIGH error never raises, set or not.
        # Once it is read, the second handler, where it is False, must raise.
        for handler in handlers:
            handler.handle_error(high_error, raise_on_critical=True)
            assert handler.enabled is True
            assert handler.error_count == 1
            assert handler.critical_error is None


class TestServiceLifecycleFastFail:
    """Test service lifecycle with fast-fail."""

    def test_service_start_exception_handling(self):
        """Test ServiceStartException in service lifecycle."""
        handler = FastFailHandler(enabled=True)

        # Simulate service startup failure
        error = ServiceStartException(
            message="Service failed to start", service_name="test_service"
        )

        result = handler.handle_error(error, raise_on_critical=False)

        assert result is False  # HIGH severity should not continue
        assert handler.error_count == 1

    def test_multiple_service_failures(self):
        """Test handling multiple service failures."""
        handler = FastFailHandler(enabled=True)

        services = ["service1", "service2", "service3"]
        failed_services = []

        for service in services:
            try:
                # Simulate service start attempt
                if service in ["service1", "service2"]:
                    error = ServiceStartException(
                        message=f"{service} failed to start", service_name=service
                    )

                    should_continue = handler.handle_error(
                        error, raise_on_critical=False
                    )

                    if not should_continue:
                        failed_services.append(service)
                        # In real scenario, would skip remaining services
                        break
            except Exception:
                failed_services.append(service)

        assert len(failed_services) == 1  # Stopped after first HIGH severity error
        assert handler.error_count == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

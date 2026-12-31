"""Unit tests for PANTHER Docker Builder system.

Tests the real DockerBuilder class with only IO-boundary mocking
(Docker daemon connection). All internal logic runs as real code.
"""

import io
import json
import logging
import subprocess
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import docker.errors
import pytest
from docker.errors import DockerException

from panther.core.docker_builder.docker_builder import DockerBuilder

pytestmark = [pytest.mark.docker_system]


class TestDockerBuilder:
    """Test DockerBuilder core functionality using real instances."""

    def test_docker_availability_check(self, real_docker_builder):
        """Test is_docker_available returns True when Docker daemon responds."""
        result = real_docker_builder.is_docker_available()

        assert result is True

    def test_docker_availability_failure_handling(
        self, real_docker_builder, mock_docker_client
    ):
        """Test is_docker_available returns False when Docker daemon is unreachable."""
        mock_docker_client.ping.side_effect = DockerException("Connection refused")

        result = real_docker_builder.is_docker_available()

        assert result is False

    def test_build_image_invalid_dockerfile(self, real_docker_builder, tmp_path):
        """Test build_image raises when given a nonexistent Dockerfile path."""
        nonexistent = tmp_path / "nonexistent" / "Dockerfile"
        context = tmp_path

        with pytest.raises(Exception):
            real_docker_builder.build_image(
                impl_name="test_impl",
                version="v1.0",
                dockerfile_path=nonexistent,
                context_path=context,
                config={"build_mode": ""},
            )

    def test_multiple_docker_builders_singleton(self, mock_docker_client):
        """Test that DockerBuilder enforces singleton pattern."""
        DockerBuilder.reset_singleton()

        with patch(
            "panther.core.docker_builder.docker_builder.docker"
        ) as mock_docker_mod:
            mock_docker_mod.from_env.return_value = mock_docker_client
            errors = MagicMock()
            errors.DockerException = type("DockerException", (Exception,), {})
            errors.ImageNotFound = type("ImageNotFound", (Exception,), {})
            errors.NotFound = type("NotFound", (Exception,), {})
            errors.APIError = type("APIError", (Exception,), {})
            errors.BuildError = type("BuildError", (Exception,), {})
            mock_docker_mod.errors = errors

            builder1 = DockerBuilder.get_instance()
            builder2 = DockerBuilder.get_instance()

        assert builder1 is builder2


class TestDockerSystemIntegration:
    """Test integration between Docker system components."""

    def test_multiple_docker_builders_are_same_singleton(self, mock_docker_client):
        """Test that get_instance always returns the same singleton."""
        DockerBuilder.reset_singleton()

        with patch(
            "panther.core.docker_builder.docker_builder.docker"
        ) as mock_docker_mod:
            mock_docker_mod.from_env.return_value = mock_docker_client
            errors = MagicMock()
            errors.DockerException = type("DockerException", (Exception,), {})
            errors.ImageNotFound = type("ImageNotFound", (Exception,), {})
            errors.NotFound = type("NotFound", (Exception,), {})
            errors.APIError = type("APIError", (Exception,), {})
            errors.BuildError = type("BuildError", (Exception,), {})
            mock_docker_mod.errors = errors

            instance_a = DockerBuilder.get_instance()
            instance_b = DockerBuilder.get_instance()

        assert instance_a is instance_b
        assert instance_a.client is instance_b.client


class TestDockerSystemErrorHandling:
    """Test error handling in Docker system."""

    def test_build_image_invalid_dockerfile(self, real_docker_builder, tmp_path):
        """Test building image with a nonexistent Dockerfile raises an error."""
        invalid_path = tmp_path / "nonexistent_dockerfile"

        with pytest.raises(Exception):
            real_docker_builder.build_image(
                impl_name="test_impl",
                version="v1.0",
                dockerfile_path=invalid_path,
                context_path=tmp_path,
                config={"build_mode": ""},
            )

    def test_docker_availability_failure_handling(
        self, real_docker_builder, mock_docker_client
    ):
        """Test handling of Docker unavailability."""
        mock_docker_client.ping.side_effect = DockerException("refused")

        assert real_docker_builder.is_docker_available() is False


class TestDockerBuilderCacheIntegration:
    """Test Docker image cache integration with DockerBuilder."""

    @pytest.fixture
    def mock_docker_builder_with_cache(self, tmp_path, mock_docker_client):
        """Create a real DockerBuilder with cache for testing."""
        DockerBuilder.reset_singleton()

        with patch(
            "panther.core.docker_builder.docker_builder.docker"
        ) as mock_docker_mod:
            mock_client = mock_docker_client

            # Configure mock images for cache testing
            mock_image = Mock()
            mock_image.id = "sha256:cache_test_123"
            mock_image.tags = ["cache_test:latest"]
            mock_image.attrs = {
                "Size": 50 * 1024 * 1024,
                "Created": "2025-06-24T10:00:00Z",
            }

            mock_client.images.list.return_value = [mock_image]
            mock_client.images.get.side_effect = None
            mock_client.images.get.return_value = mock_image
            mock_docker_mod.from_env.return_value = mock_client

            errors = MagicMock()
            errors.DockerException = type("DockerException", (Exception,), {})
            errors.ImageNotFound = type("ImageNotFound", (Exception,), {})
            errors.NotFound = type("NotFound", (Exception,), {})
            errors.APIError = type("APIError", (Exception,), {})
            errors.BuildError = type("BuildError", (Exception,), {})
            mock_docker_mod.errors = errors

            builder = DockerBuilder.get_instance()
            # Set custom cache file for testing
            builder.image_cache.cache_file = tmp_path / "test_docker_cache.json"

            yield builder, mock_client

    def test_image_exists_uses_cache(self, mock_docker_builder_with_cache):
        """Test that image_exists() uses cache to reduce Docker API calls."""
        builder, mock_client = mock_docker_builder_with_cache

        # First call should populate cache and call Docker API
        result1 = builder.image_exists("cache_test:latest")
        assert result1 is True
        assert mock_client.images.get.call_count >= 1

        # Reset mock to count subsequent calls
        initial_call_count = mock_client.images.get.call_count
        mock_client.images.get.reset_mock()

        # Second call should use cache (no additional Docker API call for listing)
        result2 = builder.image_exists("cache_test:latest")
        assert result2 is True

        # Should have made fewer API calls due to caching
        assert mock_client.images.get.call_count <= initial_call_count

    def test_image_exists_fallback_on_docker_failure(self, tmp_path):
        """Test image_exists() fallback when Docker is unavailable."""
        # Create cache file with known data
        cache_file = tmp_path / "fallback_test_cache.json"
        cache_data = {
            "images": {
                "sha256:fallback123": {
                    "id": "sha256:fallback123",
                    "tags": ["fallback_test:latest"],
                    "size": 1024 * 1024,
                    "created": "2025-06-24T10:00:00Z",
                    "last_seen": time.time(),
                }
            },
            "last_refresh": time.time() - 100,
            "saved_at": time.time(),
            "version": "1.0",
        }

        with open(cache_file, "w") as f:
            json.dump(cache_data, f)

        DockerBuilder.reset_singleton()

        with patch(
            "panther.core.docker_builder.docker_builder.docker"
        ) as mock_docker_mod:
            # Mock Docker client that fails
            mock_client = Mock()
            mock_client.ping.side_effect = DockerException("Connection refused")
            mock_client.images.get.side_effect = DockerException("Connection refused")
            mock_docker_mod.from_env.return_value = mock_client

            errors = MagicMock()
            errors.DockerException = DockerException
            errors.ImageNotFound = type("ImageNotFound", (Exception,), {})
            errors.NotFound = type("NotFound", (Exception,), {})
            errors.APIError = type("APIError", (Exception,), {})
            errors.BuildError = type("BuildError", (Exception,), {})
            mock_docker_mod.errors = errors

            # Builder should initialize without exception (graceful degradation)
            builder = DockerBuilder.get_instance()
            builder.image_cache.cache_file = cache_file
            builder.image_cache._load_cache()

            # Should find image in cache even though Docker is unavailable
            cached_result = builder.image_cache.image_exists_in_cache(
                "fallback_test:latest"
            )
            assert cached_result is True

    def test_remove_dangling_images_removes_what_the_builders_client_lists(
        self, mock_docker_builder_with_cache
    ):
        """remove_dangling_images() removes each id the builder's client lists.

        The ids come from the daemon behind the builder's own client, and the
        removals go through that same client.
        """
        builder, mock_client = mock_docker_builder_with_cache
        dangling_id = "sha256:" + "d1" * 32

        # The daemon lists one dangling id PANTHER built
        mock_client.api.images.return_value = [dangling_id]
        mock_client.images.remove.return_value = None

        result = builder.remove_dangling_images()

        # The listed id is removed through the same client
        assert result is True
        mock_client.images.remove.assert_called_once_with(dangling_id, force=False)

    def test_builder_singleton_cache_persistence(self, tmp_path):
        """Test that DockerBuilder singleton maintains cache across instances."""
        cache_file = tmp_path / "singleton_cache.json"

        # Reset and create first instance
        DockerBuilder.reset_singleton()

        with patch(
            "panther.core.docker_builder.docker_builder.docker"
        ) as mock_docker_mod:
            mock_client = MagicMock()
            mock_client.ping.return_value = True
            mock_docker_mod.from_env.return_value = mock_client

            errors = MagicMock()
            errors.DockerException = type("DockerException", (Exception,), {})
            errors.ImageNotFound = type("ImageNotFound", (Exception,), {})
            errors.NotFound = type("NotFound", (Exception,), {})
            errors.APIError = type("APIError", (Exception,), {})
            errors.BuildError = type("BuildError", (Exception,), {})
            mock_docker_mod.errors = errors

            builder1 = DockerBuilder.get_instance()
            builder1.image_cache.cache_file = cache_file

            # Get second instance (should be same object)
            builder2 = DockerBuilder.get_instance()

            # Should be the same singleton instance
            assert builder1 is builder2
            assert builder1.image_cache is builder2.image_cache
            assert builder1.image_cache.cache_file == cache_file


class TestImageCachePlatformSwitch:
    """Re-entering the singleton with a new target platform switches the cache."""

    @staticmethod
    def _config(target_platform):
        from panther.config.core.models.global_config import DockerConfig, GlobalConfig

        return GlobalConfig(
            docker=DockerConfig(
                force_build_docker_image=False, target_platform=target_platform
            )
        )

    def test_reentry_with_new_platform_switches_cache_file(self, tmp_path, monkeypatch):
        """The amd64 entries are saved to the amd64 file; arm64 starts empty."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
        amd64_file = tmp_path / ".panther" / "docker_image_cache-linux-amd64.json"
        arm64_file = tmp_path / ".panther" / "docker_image_cache-linux-arm64.json"

        client = MagicMock()
        client.ping.return_value = True
        # The amd64 file holds two images, refreshed now, which the cache loads
        now = time.time()
        amd64_file.parent.mkdir(parents=True)
        amd64_file.write_text(
            json.dumps(
                {
                    "images": {
                        image_id: {
                            "id": image_id,
                            "tags": [tag],
                            "size": 1,
                            "created": "",
                            "last_seen": now,
                        }
                        for image_id, tag in (
                            ("sha256:kept", "kept:1"),
                            ("sha256:gone", "gone:1"),
                        )
                    },
                    "last_refresh": now,
                    "saved_at": now,
                    "version": "1.0",
                }
            )
        )

        DockerBuilder.reset_singleton()
        try:
            with patch(
                "panther.core.docker_builder.docker_builder.docker"
            ) as mock_docker_mod:
                mock_docker_mod.from_env.return_value = client
                builder = DockerBuilder.get_instance(
                    build_log_file=False, global_config=self._config("linux/amd64")
                )
                assert builder.image_cache.cache_file == amd64_file

                # The removal changes only the in-memory cache, which the switch
                # must save to the amd64 file.
                builder.image_cache.remove_image("sha256:gone")

                again = DockerBuilder.get_instance(
                    build_log_file=False, global_config=self._config("linux/arm64")
                )
        finally:
            DockerBuilder.reset_singleton()

        assert again is builder
        assert builder.image_cache.target_platform == "linux/arm64"
        assert builder.image_cache.cache_file == arm64_file
        assert builder.image_cache.get_cache_stats()["total_images"] == 0
        assert set(json.loads(amd64_file.read_text())["images"]) == {"sha256:kept"}
        assert (
            not arm64_file.exists()
            or json.loads(arm64_file.read_text())["images"] == {}
        )


GITHUB_TOKEN_VALUE = "ghp-canary-hidden"
PROXY = "http://me:proxy-canary@proxy:3128"


class _Lines(logging.Handler):
    """Keep the message of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def logged_builder(mock_docker_client, home):
    """Build a real DockerBuilder whose DEBUG lines are collected.

    The daemon is a mock and the ``docker`` command line is replaced at the
    subprocess boundary: every call succeeds when Buildx is available, and
    fails otherwise; the Buildx build, which runs through ``subprocess.Popen``,
    prints nothing and exits 0. Each patch and handler is undone at teardown
    even when building the DockerBuilder raised.
    """
    with ExitStack() as undo:

        def make(buildx_available):
            calls = []

            def run(cmd, *args, **kwargs):
                calls.append(list(cmd))
                if not buildx_available:
                    return subprocess.CompletedProcess(cmd, 1, "", "buildx: not found")
                return subprocess.CompletedProcess(cmd, 0, "default\n", "")

            def popen(cmd, *args, **kwargs):
                calls.append(list(cmd))
                return SimpleNamespace(
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                    wait=lambda timeout=None: 0,
                    poll=lambda: 0,
                    kill=lambda: None,
                )

            undo.enter_context(
                patch(
                    "panther.core.docker_builder.docker_builder.subprocess.run",
                    side_effect=run,
                )
            )
            undo.enter_context(
                patch(
                    "panther.core.docker_builder.docker_builder.subprocess.Popen",
                    side_effect=popen,
                )
            )
            DockerBuilder.reset_singleton()
            with patch(
                "panther.core.docker_builder.docker_builder.docker"
            ) as mock_docker_mod:
                mock_docker_mod.from_env.return_value = mock_docker_client
                mock_docker_mod.errors = docker.errors
                builder = DockerBuilder(build_log_file=False)
            lines = _Lines()
            logger = builder.logger
            undo.callback(logger.setLevel, logger.level)
            logger.setLevel(logging.DEBUG)
            logger.addHandler(lines)
            undo.callback(logger.removeHandler, lines)
            return builder, lines.lines, calls

        yield make
    DockerBuilder.reset_singleton()


def _raise_runtime_error(self, *args, **kwargs):
    raise RuntimeError("DockerBuilder() failed")


def test_the_builder_fixture_restores_its_subprocess_patches_when_the_builder_raises(
    request, monkeypatch
):
    """logged_builder undoes its subprocess patches when DockerBuilder() raises."""
    original_run = subprocess.run
    original_popen = subprocess.Popen

    def check_restored():
        leaked = [
            name
            for name, original in (("run", original_run), ("Popen", original_popen))
            if getattr(subprocess, name) is not original
        ]
        subprocess.run = original_run
        subprocess.Popen = original_popen
        assert not leaked, f"logged_builder left subprocess {leaked} patched"

    # Registered before the fixture is set up, so it runs after its teardown.
    request.addfinalizer(check_restored)
    make = request.getfixturevalue("logged_builder")
    monkeypatch.setattr(DockerBuilder, "__init__", _raise_runtime_error)

    with pytest.raises(RuntimeError):
        make(True)


def _build(builder, tmp_path, dockerfile_text):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(dockerfile_text)
    return builder.build_image(
        impl_name="picoquic",
        version="rfc9000",
        dockerfile_path=dockerfile,
        context_path=tmp_path,
        config={
            "build_mode": "",
            "runtime_mode": "minimal",
            "z3_source": "local",
            "commit": "abc123",
            "dependencies": {},
            "resolved_docker": {
                "build_args": {
                    "GITHUB_TOKEN": GITHUB_TOKEN_VALUE,
                    "MODE": "plain",
                    "HTTP_PROXY": PROXY,
                }
            },
        },
    )


def _lines_starting(lines, prefix):
    return [line for line in lines if line.startswith(prefix)]


class TestBuildLogLinesMaskSecrets:
    """A build's log lines mask a secret build argument.

    The DEBUG lines and the INFO 'Successfully built' line mask it; Docker receives it.
    """

    def test_the_configuration_line_masks_a_secret_build_argument(
        self, logged_builder, tmp_path
    ):
        """'Receiving configuration' names the argument, never its value."""
        builder, lines, _ = logged_builder(buildx_available=False)

        _build(builder, tmp_path, "FROM ubuntu:22.04\n")

        received = _lines_starting(lines, "Receiving configuration")
        assert len(received) == 1
        assert "GITHUB_TOKEN" in received[0]
        assert "'MODE': 'plain'" in received[0]
        assert GITHUB_TOKEN_VALUE not in received[0]

    def test_the_built_line_masks_a_secret_build_argument(
        self, logged_builder, tmp_path
    ):
        """The INFO 'Successfully built' line names the argument, never its value."""
        builder, lines, _ = logged_builder(buildx_available=False)

        _build(builder, tmp_path, "FROM ubuntu:22.04\n")

        built = _lines_starting(lines, "Successfully built Docker image")
        assert len(built) == 1
        assert "GITHUB_TOKEN" in built[0]
        assert "'MODE': 'plain'" in built[0]
        assert GITHUB_TOKEN_VALUE not in built[0]

    def test_docker_receives_the_secret_build_argument(self, logged_builder, tmp_path):
        """The build itself gets the value the lines mask."""
        builder, _, _ = logged_builder(buildx_available=False)

        _build(builder, tmp_path, "FROM ubuntu:22.04\n")

        buildargs = builder.client.images.build.call_args.kwargs["buildargs"]
        assert buildargs["GITHUB_TOKEN"] == GITHUB_TOKEN_VALUE

    def test_the_buildx_command_line_masks_a_secret_build_argument(
        self, logged_builder, tmp_path
    ):
        """'Executing buildx command' masks the value; the command keeps it."""
        builder, lines, calls = logged_builder(buildx_available=True)
        builder.client.images.get.side_effect = None
        builder.client.images.get.return_value = MagicMock(id="sha256:built")

        _build(
            builder,
            tmp_path,
            "FROM ubuntu:22.04\nRUN --mount=type=cache,target=/var/cache/apt true\n",
        )

        executing = _lines_starting(lines, "Executing buildx command")
        assert len(executing) == 1
        assert "--build-arg GITHUB_TOKEN=<" in executing[0]
        assert "--build-arg MODE=plain" in executing[0]
        assert GITHUB_TOKEN_VALUE not in executing[0]
        assert "--build-arg HTTP_PROXY=http://<REDACTED>@proxy:3128" in executing[0]
        assert "proxy-canary" not in "\n".join(lines)
        builds = [c for c in calls if c[:3] == ["docker", "buildx", "build"]]
        assert len(builds) == 1
        assert f"GITHUB_TOKEN={GITHUB_TOKEN_VALUE}" in builds[0]
        assert f"HTTP_PROXY={PROXY}" in builds[0]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

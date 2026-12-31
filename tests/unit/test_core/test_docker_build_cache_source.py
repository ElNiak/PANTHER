"""``docker.cache_from`` reaches both Docker build paths.

The buildx path passes it as ``--cache-from <value>``; the plain Docker build
passes it as ``cache_from=[<value>]``. Both are driven through
``DockerBuilder.build_image`` with the Docker client and every ``subprocess.run``
and ``subprocess.Popen`` call mocked, and with HOME set to a temporary
directory.
"""

import io
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.global_config import DockerConfig, GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder

CACHE_SOURCE = "registry.example/panther/cache:latest"


@pytest.fixture
def build_context(tmp_path, monkeypatch):
    """Provide a build context with a plain Dockerfile and an isolated HOME."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    context = tmp_path / "context"
    context.mkdir()
    (context / "Dockerfile").write_text("FROM ubuntu:22.04\n")
    DockerBuilder.reset_singleton()
    yield context
    DockerBuilder.reset_singleton()


def _build(context, buildx_available, **docker_fields):
    """Build one image with a mocked client and return the client and commands.

    Args:
        context: The build context directory, holding a Dockerfile.
        buildx_available: Whether the mocked ``docker buildx`` calls succeed.
        **docker_fields: Fields of the ``DockerConfig`` the build runs under.

    Returns:
        The mocked Docker client and the list of commands passed to
        ``subprocess.run`` and ``subprocess.Popen``.
    """
    commands = []

    def fake_run(cmd, *args, **kwargs):
        commands.append(list(cmd))
        if not buildx_available and cmd[:2] == ["docker", "buildx"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no buildx")
        stdout = "default\n" if cmd[:3] == ["docker", "context", "show"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    def fake_popen(cmd, *args, **kwargs):
        # The Buildx build runs through Popen: it prints nothing and exits 0
        commands.append(list(cmd))
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )

    client = MagicMock()
    client.ping.return_value = True
    client.images.build.return_value = (MagicMock(id="sha256:built"), [])
    client.images.get.return_value = MagicMock(id="sha256:built")
    config = GlobalConfig(docker=DockerConfig(**docker_fields))

    with (
        patch("panther.core.docker_builder.docker_builder.docker") as mock_docker_mod,
        patch(
            "panther.core.docker_builder.docker_builder.subprocess.run",
            side_effect=fake_run,
        ),
        patch(
            "panther.core.docker_builder.docker_builder.subprocess.Popen",
            side_effect=fake_popen,
        ),
    ):
        mock_docker_mod.from_env.return_value = client
        builder = DockerBuilder.get_instance(build_log_file=False, global_config=config)
        tag = builder.build_image(
            impl_name="cache_source_probe",
            version="v1",
            dockerfile_path=context / "Dockerfile",
            context_path=context,
            config={"build_mode": "", "runtime_mode": "minimal"},
        )
    assert tag
    return client, commands


def _buildx_build_command(commands):
    """Return the one ``docker buildx build`` command among ``commands``."""
    builds = [cmd for cmd in commands if cmd[:3] == ["docker", "buildx", "build"]]
    assert len(builds) == 1
    return builds[0]


class TestPlainDockerBuild:
    """The docker-py build gets ``cache_from`` as a one-item list."""

    def test_cache_from_is_passed(self, build_context):
        """A configured cache source reaches ``images.build``."""
        client, commands = _build(
            build_context, buildx_available=False, cache_from=CACHE_SOURCE
        )

        assert client.images.build.call_args.kwargs["cache_from"] == [CACHE_SOURCE]
        assert not [cmd for cmd in commands if cmd[:3] == ["docker", "buildx", "build"]]

    def test_no_cache_from_by_default(self, build_context):
        """Without the key the build passes no cache source."""
        client, _ = _build(build_context, buildx_available=False)

        assert client.images.build.call_args.kwargs.get("cache_from") is None


class TestBuildxBuild:
    """The buildx build gets ``--cache-from <value>``."""

    def test_cache_from_is_passed(self, build_context):
        """A configured cache source reaches the buildx command line."""
        client, commands = _build(
            build_context,
            buildx_available=True,
            multi_platform=True,
            cache_from=CACHE_SOURCE,
        )

        command = _buildx_build_command(commands)
        index = command.index("--cache-from")
        assert command[index + 1] == CACHE_SOURCE
        client.images.build.assert_not_called()

    def test_no_cache_from_by_default(self, build_context):
        """Without the key the buildx command has no ``--cache-from``."""
        _, commands = _build(build_context, buildx_available=True, multi_platform=True)

        assert "--cache-from" not in _buildx_build_command(commands)

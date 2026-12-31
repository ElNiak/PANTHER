"""``panther admin docker --export-registry`` writes each image's arch and OS.

Each exported image carries the Docker SDK's ``Architecture`` and ``Os``
beside its id, tags, size and creation time. Only the Docker SDK is mocked, so
nothing reaches a daemon.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from panther.cli.commands.admin import admin
from panther.core.docker_builder import DockerBuilder


def image(image_id, tags, attrs):
    """Return a mocked Docker SDK image.

    Args:
        image_id: The image's id, as the SDK gives it.
        tags: The image's tags.
        attrs: The image's inspect attributes, a plain dict.

    Returns:
        The mocked image.
    """
    img = MagicMock()
    img.id = image_id
    img.tags = tags
    img.attrs = attrs
    return img


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Point HOME at ``tmp_path`` and give the builder a mocked Docker client.

    Yields:
        The mocked client that ``DockerBuilder`` receives from ``docker.from_env``.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    mocked = MagicMock()
    mocked.ping.return_value = True
    DockerBuilder.reset_singleton()
    try:
        with patch("panther.core.docker_builder.docker_builder.docker") as docker_mod:
            docker_mod.from_env.return_value = mocked
            yield mocked
    finally:
        DockerBuilder.reset_singleton()


def test_the_export_carries_architecture_and_os(client, tmp_path):
    client.images.list.return_value = [
        image(
            "sha256:arm",
            ["panther_picoquic:latest"],
            {
                "Size": 2 * 1024 * 1024,
                "Created": "2026-11-01T10:00:00Z",
                "Architecture": "arm64",
                "Os": "linux",
            },
        ),
        image("sha256:bare", [], {"Size": 1024}),
    ]
    out = tmp_path / "registry.json"

    result = CliRunner().invoke(
        admin, ["docker", "--export-registry", str(out)], obj={}
    )

    assert result.exit_code == 0, result.output
    assert json.loads(out.read_text(encoding="utf-8")) == [
        {
            "Id": "sha256:arm",
            "Tags": ["panther_picoquic:latest"],
            "Size": 2 * 1024 * 1024,
            "Created": "2026-11-01T10:00:00Z",
            "Architecture": "arm64",
            "Os": "linux",
        },
        {
            "Id": "sha256:bare",
            "Tags": [],
            "Size": 1024,
            "Created": "",
            "Architecture": "",
            "Os": "",
        },
    ]

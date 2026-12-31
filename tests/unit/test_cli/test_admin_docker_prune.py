"""``panther admin docker`` keeps PANTHER's Docker registry in step with Docker.

``--prune-cache`` drops the registry entries older than ``--cache-max-age``
days, and ``--images-all`` and ``--images-services`` drop the entry of each
image they remove. The registry is the real one, at ``~/.panther`` under a
temporary HOME; only the Docker SDK is mocked, so nothing reaches a daemon.
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from docker.errors import APIError

from panther.cli.commands.admin import admin
from panther.core.docker_builder import DockerBuilder
from panther.core.docker_builder.caching.docker_registry import (
    DockerRegistry,
    DockerResource,
    DockerResourceType,
)


def image(image_id, tag, labels=("panther.built=true",)):
    """Return a mocked Docker SDK image with one tag.

    Args:
        image_id: The image's id, as the SDK gives it.
        tag: The image's only tag.
        labels: The image's labels, each as ``key=value``; PANTHER's by default.

    Returns:
        The mocked image.
    """
    img = MagicMock()
    img.id = image_id
    img.tags = [tag]
    img.filter_labels = labels
    return img


def put_on_the_daemon(client, *images):
    """Make the mocked client list ``images``, as its label filter selects them."""

    def listed(filters=None):
        wanted = (filters or {}).get("label")
        return [img for img in images if wanted is None or wanted in img.filter_labels]

    client.images.list.side_effect = listed


def register(image_id, age_days=0):
    """Register an image in the registry at ``~/.panther``, created ``age_days`` ago.

    Args:
        image_id: The resource id, the image's SDK id.
        age_days: How many days before now the entry was created.
    """
    DockerRegistry().register_resource(
        DockerResource(
            resource_id=image_id,
            resource_type=DockerResourceType.IMAGE,
            name=f"name-of-{image_id}",
            created_at=(datetime.now() - timedelta(days=age_days)).isoformat(),
            tags={"panther": "true"},
            metadata={},
        )
    )


def registered_ids():
    """Return the resource ids a fresh registry loads from ``~/.panther``."""
    return set(DockerRegistry().registry["resources"])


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


def invoke(*args):
    """Run ``panther admin docker`` with ``args`` and return the result."""
    return CliRunner().invoke(admin, ["docker", *args], obj={})


def test_prune_cache_drops_registry_entries_older_than_max_age(client):
    """Entries older than --cache-max-age days go; younger ones stay."""
    register("sha256:old", age_days=30)
    register("sha256:recent", age_days=1)

    result = invoke("--prune-cache", "--cache-max-age", "7")

    assert result.exit_code == 0, result.output
    assert registered_ids() == {"sha256:recent"}
    assert "Registry: 1 entries older than 7 days removed" in result.output
    client.images.prune.assert_called_once_with(
        filters={"until": "168h", "label": "panther.built=true"}
    )


def test_prune_cache_prunes_the_registry_when_a_docker_prune_fails(client):
    """A Docker prune that fails does not keep stale registry entries."""
    register("sha256:old", age_days=30)
    client.containers.prune.side_effect = APIError("the daemon is restarting")

    result = invoke("--prune-cache")

    assert result.exit_code == 0, result.output
    assert registered_ids() == set()


def test_images_all_unregisters_each_removed_image(client):
    """--images-all drops the entry of every image it removes, and only those."""
    kept = image("sha256:kept", "panther_kept:latest")
    removed = image("sha256:removed", "panther_removed:latest")
    unrelated = image("sha256:unrelated", "panther_notes:latest", labels=())
    put_on_the_daemon(client, kept, removed, unrelated)

    def remove(image_id, force):
        if image_id == kept.id:
            raise APIError("image is in use")

    client.images.remove.side_effect = remove
    for img in (kept, removed, unrelated):
        register(img.id)

    result = invoke("--images-all")

    assert result.exit_code == 0, result.output
    assert registered_ids() == {kept.id, unrelated.id}


def test_images_services_unregisters_each_removed_service_image(client):
    """--images-services drops the entries of the service images it removes."""
    service = image("sha256:service", "picoquic-rfc9000:latest")
    base = image("sha256:base", "panther_base_service:latest")
    unrelated = image("sha256:unrelated", "acme_panther:latest", labels=())
    put_on_the_daemon(client, service, base, unrelated)
    for img in (service, base, unrelated):
        register(img.id)

    result = invoke("--images-services")

    assert result.exit_code == 0, result.output
    client.images.remove.assert_called_once_with(service.id, force=True)
    assert registered_ids() == {base.id, unrelated.id}

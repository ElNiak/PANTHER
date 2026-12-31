"""PANTHER's dangling-image cleanup removes only the images PANTHER built.

Every image PANTHER builds carries the label ``panther.built=true``: the
docker-py build, the Buildx build and the localhost environment's own
``docker build`` all stamp it. The cleanup asks the daemon for the ids of the
dangling images that carry the label, so a foreign dangling image is never
listed or removed, and an image another process removes after the listing is
counted as gone. An image that cannot be removed (the daemon's 409 for an
image in use) is logged at WARNING, the rest are still removed, and the
cleanup reports False. A daemon that stops answering ends the removals with
one ERROR. A failed listing removes nothing, not even an image the image
cache still lists as dangling, and reports False. Ids are logged as 12 hex
characters, as ``docker images`` shows them, also inside the text of
docker-py's errors, which holds the request URL.

The fake daemon answers docker-py's low-level API; the client's ``images``
is docker-py's own ImageCollection over it, so the high-level calls behave
as they do against a real daemon.
"""

import io
import logging
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import docker.errors
import pytest
import requests.exceptions
from docker.models.images import ImageCollection

from panther.core.docker_builder.caching.docker_image_cache import (
    CachedImage,
    DockerImageCache,
)
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)

# The label every image PANTHER builds carries, as the daemon filters on it.
LABEL_KEY = "panther.built"
LABEL_VALUE = "true"
LABEL = f"{LABEL_KEY}={LABEL_VALUE}"

# Image ids as the daemon gives them: "sha256:" and 64 hex characters.
FOREIGN = "sha256:" + "f0" * 32
OURS = "sha256:" + "0a" * 32
TAGGED = "sha256:" + "7a" * 32
BUSY = "sha256:" + "b5" * 32
GONE = "sha256:" + "90" * 32
FIRST = "sha256:" + "11" * 32
SECOND = "sha256:" + "22" * 32
THIRD = "sha256:" + "33" * 32
RETAGGED = "sha256:" + "4e" * 32

# The Docker command line is replaced at the subprocess boundary only.
SUBPROCESS_RUN = "panther.core.docker_builder.docker_builder.subprocess.run"
SUBPROCESS_POPEN = "panther.core.docker_builder.docker_builder.subprocess.Popen"
DOCKER_MODULE = "panther.core.docker_builder.docker_builder.docker"
BUILDX_VERSION = "github.com/docker/buildx v0.17.0 6ae7e64\n"
BUILD_CONFIG = {
    "build_mode": "",
    "runtime_mode": "minimal",
    "z3_source": "local",
    "commit": "abc123",
    "dependencies": {},
}


def short(image_id):
    """Return the 12 hex characters ``docker images`` shows for an id."""
    return image_id.split(":", 1)[-1][:12]


class FakeDaemon:
    """A daemon's image store behind docker-py's low-level API.

    It honours the dangling and label filters, and docker-py's own
    ImageCollection runs over it.

    Args:
        images: The images on the daemon, each with ``id``, ``tags`` and
            ``labels``.
        remove_errors: ``(id, error)`` pairs: removing that id raises that
            error.
        list_error: An error the listing raises, or None.
        vanish_after_listing: Ids another process removes right after the
            daemon answers the listing.
    """

    def __init__(
        self, images, remove_errors=(), list_error=None, vanish_after_listing=()
    ):
        """Store the daemon's images and its answers."""
        self.store = {image.id: image for image in images}
        self.remove_errors = dict(remove_errors)
        self.list_error = list_error
        self.vanish_after_listing = list(vanish_after_listing)
        self.list_filters = []
        self.remove_calls = []

    def client(self):
        """Return a client whose ``images`` is docker-py's ImageCollection."""
        client = SimpleNamespace(api=self)
        client.images = ImageCollection(client=client)
        return client

    def images(self, name=None, quiet=False, all=False, filters=None):
        """List the images that pass ``filters``, as ``GET /images/json`` does."""
        self.list_filters.append(dict(filters or {}))
        if self.list_error is not None:
            raise self.list_error
        filters = filters or {}
        found = list(self.store.values())
        if filters.get("dangling"):
            found = [image for image in found if not image.tags]
        wanted = filters.get("label")
        if wanted is not None:
            for label in [wanted] if isinstance(wanted, str) else list(wanted):
                key, _, value = label.partition("=")
                found = [
                    image
                    for image in found
                    if key in image.labels and (not value or image.labels[key] == value)
                ]
        for image_id in self.vanish_after_listing:
            self.store.pop(image_id, None)
        if quiet:
            return [image.id for image in found]
        return [{"Id": image.id} for image in found]

    def inspect_image(self, image):
        """Inspect one image, as ``GET /images/{id}/json`` does."""
        if image not in self.store:
            raise docker.errors.ImageNotFound(f"No such image: {image}")
        found = self.store[image]
        return {
            "Id": found.id,
            "RepoTags": list(found.tags),
            "Config": {"Labels": dict(found.labels)},
        }

    def remove_image(self, image, force=False, noprune=False):
        """Remove one image by id, or refuse as the daemon does."""
        self.remove_calls.append(image)
        if image in self.remove_errors:
            raise self.remove_errors[image]
        if image not in self.store:
            raise docker.errors.NotFound(f"No such image: {image}")
        del self.store[image]


def removal_url(image_id):
    """Return the URL docker-py requests to remove an image."""
    return (
        f"http+docker://localhost/v1.47/images/{image_id}" "?force=False&noprune=False"
    )


def in_use(image_id):
    """Return the daemon's 409 for an image a running container uses.

    docker-py gives the error the response, so its text holds the request URL
    and the full id.
    """
    response = requests.Response()
    response.status_code = 409
    response.reason = "Conflict"
    response.url = removal_url(image_id)
    return docker.errors.APIError(
        "409 Client Error: Conflict",
        response=response,
        explanation=f"conflict: unable to delete {short(image_id)} (cannot be "
        "forced) - image is being used by running container 297ebdc0",
    )


def image(image_id, tags=(), labels=None):
    """Return one image of the fake daemon."""
    return SimpleNamespace(id=image_id, tags=list(tags), labels=dict(labels or {}))


def ours(image_id, tags=()):
    """Return one image PANTHER built."""
    return image(image_id, tags, {LABEL_KEY: LABEL_VALUE, "runtime.mode": "minimal"})


class Records(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        """Start with no records."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep one record."""
        self.records.append(record)

    def messages(self, level=None):
        """Return the messages logged at ``level``, or at any level."""
        return [
            r.getMessage() for r in self.records if level is None or r.levelno == level
        ]


@pytest.fixture
def cache(tmp_path, home):
    """A real image cache with its file under ``tmp_path``, and its records."""
    image_cache = DockerImageCache(cache_file=tmp_path / "c.json")
    records = Records()
    image_cache.logger.addHandler(records)
    yield image_cache, records
    image_cache.logger.removeHandler(records)


def test_a_foreign_dangling_image_survives_and_panthers_own_is_removed(cache):
    image_cache, _ = cache
    daemon = FakeDaemon(
        [image(FOREIGN), ours(OURS), ours(TAGGED, tags=["picoquic:latest"])]
    )

    result = image_cache.remove_dangling_images(daemon.client())

    assert daemon.remove_calls == [OURS]
    assert sorted(daemon.store) == sorted([FOREIGN, TAGGED])
    assert result is True


def test_an_image_in_use_does_not_stop_the_cleanup(cache):
    image_cache, records = cache
    daemon = FakeDaemon([ours(BUSY), ours(OURS)], remove_errors=[(BUSY, in_use(BUSY))])

    result = image_cache.remove_dangling_images(daemon.client())

    assert daemon.remove_calls == [BUSY, OURS]
    assert sorted(daemon.store) == [BUSY]
    assert result is False
    warnings = records.messages(logging.WARNING)
    assert [m for m in warnings if short(BUSY) in m and "409" in m], warnings
    assert records.messages(logging.ERROR) == []


def test_every_logged_id_is_the_12_hex_characters_docker_images_shows(cache):
    image_cache, records = cache
    daemon = FakeDaemon(
        [ours(BUSY), ours(GONE), ours(OURS)],
        remove_errors=[
            (BUSY, in_use(BUSY)),
            (GONE, docker.errors.NotFound(f"No such image: {GONE}")),
        ],
    )

    image_cache.remove_dangling_images(daemon.client())

    assert daemon.remove_calls == [BUSY, GONE, OURS]
    messages = records.messages()
    assert [m for m in messages if "sha256:" in m] == []
    for image_id in (BUSY, GONE, OURS):
        assert [m for m in messages if short(image_id) in m], messages


def test_an_image_removed_by_another_process_after_the_listing_counts_as_gone(
    cache,
):
    image_cache, records = cache
    daemon = FakeDaemon([ours(GONE), ours(OURS)], vanish_after_listing=[GONE])

    result = image_cache.remove_dangling_images(daemon.client())

    assert daemon.remove_calls == [GONE, OURS]
    assert daemon.store == {}
    assert result is True
    assert records.messages(logging.ERROR) == []
    assert records.messages(logging.WARNING) == []


@pytest.mark.parametrize(
    "no_answer",
    [
        requests.exceptions.ReadTimeout(
            "UnixHTTPConnectionPool(host='localhost', port=None): "
            "Read timed out. (read timeout=60)"
        ),
        requests.exceptions.ConnectionError(
            "('Connection aborted.', ConnectionResetError(54, "
            "'Connection reset by peer'))"
        ),
        requests.exceptions.ConnectionError(
            "UnixHTTPConnectionPool(host='localhost', port=None): Max retries "
            f"exceeded with url: {removal_url(SECOND)} (Caused by "
            "NewConnectionError('Failed to establish a new connection: "
            "[Errno 61] Connection refused'))"
        ),
    ],
    ids=["timeout", "connection-error", "connection-refused"],
)
def test_a_daemon_that_stops_answering_ends_the_cleanup_with_one_error(
    cache, no_answer
):
    image_cache, records = cache
    daemon = FakeDaemon(
        [ours(FIRST), ours(SECOND), ours(THIRD)],
        remove_errors=[(SECOND, no_answer)],
    )

    result = image_cache.remove_dangling_images(daemon.client())

    assert daemon.remove_calls == [FIRST, SECOND]
    assert sorted(daemon.store) == sorted([SECOND, THIRD])
    assert result is False
    errors = records.messages(logging.ERROR)
    assert len(errors) == 1, errors
    assert short(SECOND) in errors[0] and "2 of 3" in errors[0], errors
    assert "sha256:" not in errors[0], errors
    assert records.messages(logging.WARNING) == []


def test_a_failed_listing_removes_nothing(cache):
    image_cache, records = cache
    daemon = FakeDaemon(
        [image(FOREIGN), ours(OURS)],
        list_error=docker.errors.APIError("500 Server Error"),
    )

    result = image_cache.remove_dangling_images(daemon.client())

    assert daemon.remove_calls == []
    assert result is False
    assert records.messages(logging.ERROR)


def test_a_failed_listing_removes_no_image_the_cache_lists_as_dangling(cache):
    image_cache, _ = cache
    # The cache still lists RETAGGED as dangling; the daemon has tagged it
    # since, so removing it by id would delete the image picoquic:latest names.
    image_cache._cache[RETAGGED] = CachedImage(
        id=RETAGGED,
        tags=[],
        size=1,
        created="2025-06-24T10:00:00Z",
        last_seen=time.time(),
    )
    daemon = FakeDaemon(
        [ours(RETAGGED, tags=["picoquic:latest"])],
        list_error=docker.errors.APIError("500 Server Error"),
    )

    result = image_cache.remove_dangling_images(daemon.client())

    assert daemon.remove_calls == []
    assert sorted(daemon.store) == [RETAGGED]
    assert result is False


class FakeDockerCli:
    """The ``docker`` command line: records each call, Buildx on or off."""

    def __init__(self, buildx_available):
        """Store whether ``docker buildx`` is there."""
        self.buildx_available = buildx_available
        self.calls = []

    def run(self, cmd, *args, **kwargs):
        """Answer one ``subprocess.run`` call."""
        self.calls.append(list(cmd))
        if cmd[:3] == ["docker", "buildx", "version"]:
            if not self.buildx_available:
                return subprocess.CompletedProcess(cmd, 1, "", "buildx: not found")
            return subprocess.CompletedProcess(cmd, 0, BUILDX_VERSION, "")
        return subprocess.CompletedProcess(cmd, 0, "default\n", "")

    def popen(self, cmd, *args, **kwargs):
        """Start one ``subprocess.Popen`` call: a build that prints nothing."""
        self.calls.append(list(cmd))
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )

    def buildx_build_command(self):
        """Return the one ``docker buildx build`` command line."""
        builds = [c for c in self.calls if c[:3] == ["docker", "buildx", "build"]]
        assert len(builds) == 1, self.calls
        return builds[0]


@pytest.fixture
def make_builder(mock_docker_client, home):
    """Build a real DockerBuilder over a mock daemon and a fake docker CLI."""
    patches = []

    def make(buildx_available):
        cli = FakeDockerCli(buildx_available)
        for target, fake in ((SUBPROCESS_RUN, cli.run), (SUBPROCESS_POPEN, cli.popen)):
            subprocess_patch = patch(target, side_effect=fake)
            subprocess_patch.start()
            patches.append(subprocess_patch)
        DockerBuilder.reset_singleton()
        with patch(DOCKER_MODULE) as docker_module:
            docker_module.from_env.return_value = mock_docker_client
            docker_module.errors = docker.errors
            builder = DockerBuilder(build_log_file=False)
        return builder, cli

    yield make
    for subprocess_patch in patches:
        subprocess_patch.stop()


def label_after_flag(command, flag):
    return [command[i + 1] for i, arg in enumerate(command[:-1]) if arg == flag]


def test_the_docker_py_build_stamps_the_label(make_builder, tmp_path):
    builder, _ = make_builder(buildx_available=False)
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM ubuntu:22.04\n")

    tag = builder.build_image(
        impl_name="picoquic",
        version="rfc9000",
        dockerfile_path=dockerfile,
        context_path=tmp_path,
        config=dict(BUILD_CONFIG),
    )

    assert tag
    kwargs = builder.client.images.build.call_args.kwargs
    assert kwargs.get("labels") == {LABEL_KEY: LABEL_VALUE}


def test_the_buildx_build_stamps_the_label(make_builder, tmp_path):
    builder, cli = make_builder(buildx_available=True)
    builder.client.images.get.side_effect = None
    builder.client.images.get.return_value = MagicMock(id="sha256:built")
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM ubuntu:22.04\nRUN --mount=type=cache,target=/var/cache/apt true\n"
    )

    tag = builder.build_image(
        impl_name="picoquic",
        version="rfc9000",
        dockerfile_path=dockerfile,
        context_path=tmp_path,
        config=dict(BUILD_CONFIG),
    )

    assert tag
    builder.client.images.build.assert_not_called()
    assert label_after_flag(cli.buildx_build_command(), "--label") == [LABEL]


def test_the_localhost_environment_build_stamps_the_label(tmp_path):
    commands = []
    environment = SimpleNamespace(
        logger=logging.getLogger("test_localhost_environment_build"),
        emit_docker_build_started=lambda *args, **kwargs: None,
        emit_docker_build_completed=lambda *args, **kwargs: None,
        execute_command=lambda cmd, **kwargs: commands.append(list(cmd)),
    )
    dockerfile = Path(tmp_path) / "Dockerfile"
    dockerfile.write_text("FROM ubuntu:20.04\n")

    StagedDockerMixin.build_environment_image(
        environment, dockerfile_path=dockerfile, image_name="localhost_x:latest"
    )

    assert len(commands) == 1
    command = commands[0]
    assert command[:2] == ["docker", "build"]
    assert label_after_flag(command, "--label") == [LABEL]

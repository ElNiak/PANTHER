"""A Docker build is named, given its arguments and built for one platform.

That platform follows from the Dockerfile the build uses, and from no other file
that was built before it in the same process. With ``docker.use_buildx: false``
a file that needs BuildKit is built with Buildx, for the target platform, and
any other file for the machine's own. Where the two differ, a name taken from
the wrong file would let a later run use an image of the wrong platform.

The Docker daemon and the ``docker`` command are replaced; the builder is real,
under a temporary ``HOME``.
"""

import io
import logging
import platform
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import ImageNotFound

from panther.config.core.models.global_config import (
    DockerConfig,
    GlobalConfig,
    ServiceDockerOverrideConfig,
)
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)

BUILDER_MODULE = "panther.core.docker_builder.docker_builder"
TEXTS = {
    "plain": "FROM panther_base_service\n",
    "buildkit": "FROM panther_base_service\nARG TARGETARCH\n",
}
ARM, AMD = "linux/arm64", "linux/amd64"


class Docker:
    """A Docker that keeps the name and the platforms of each build."""

    def __init__(self):
        self.builds = []
        self.with_buildx = []  # the names of the images that Buildx built
        self.images = set()
        self.client = MagicMock()
        self.client.images.get.side_effect = self.get
        self.client.images.build.side_effect = self.build

    def get(self, name):
        if name not in self.images:
            raise ImageNotFound(name)
        return MagicMock()

    def keep(self, name, given, arguments):
        """Record what a build was given that names a platform."""
        self.images.add(name)
        self.builds.append(
            {
                "name": name,
                "platform": given,
                "TARGETPLATFORM": arguments["TARGETPLATFORM"],
                "TARGETARCH": arguments["TARGETARCH"],
                "BASE_IMAGE": arguments["BASE_IMAGE"],
            }
        )

    def build(self, **given):
        """Build without Buildx."""
        self.keep(given["tag"], given["platform"], given["buildargs"])
        return MagicMock(id="sha256:abc"), []

    def popen(self, command, *args, **kwargs):
        """Build with Buildx, which prints nothing and exits 0."""
        pairs = list(zip(command, command[1:]))
        arguments = dict(v.split("=", 1) for k, v in pairs if k == "--build-arg")
        name = command[command.index("--tag") + 1]
        self.keep(name, dict(pairs)["--platform"], arguments)
        self.with_buildx.append(name)
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """A Docker on an ARM machine, with Buildx installed."""
    monkeypatch.chdir(tmp_path)  # a build's log goes to the current folder
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    works = subprocess.CompletedProcess([], 0, "default\n", "")
    fake = Docker()
    DockerBuilder.reset_singleton()
    with (
        patch(f"{BUILDER_MODULE}.docker.from_env", return_value=fake.client),
        patch(f"{BUILDER_MODULE}.subprocess.run", return_value=works),
        patch(f"{BUILDER_MODULE}.subprocess.Popen", side_effect=fake.popen),
    ):
        yield fake
    DockerBuilder.reset_singleton()


def settings(target=AMD, use_buildx=False):
    """Return a global config for ``target`` that forces no build."""
    return GlobalConfig(
        docker=DockerConfig(
            target_platform=target,
            use_buildx=use_buildx,
            force_build_docker_image=False,
        )
    )


def dockerfile(folder, kind):
    """Write a Dockerfile of this kind in a folder of its own and return it."""
    path = folder / kind / "Dockerfile"
    path.parent.mkdir(exist_ok=True)
    path.write_text(TEXTS[kind])
    return path


def build(folder, kind, config, own=None, **given):
    """Build the image called ``kind`` from the Dockerfile of that kind.

    ``own`` is the service's own Docker configuration.
    """
    path = dockerfile(folder, kind)
    return DockerBuilder.get_instance(global_config=config).build_image(
        impl_name=kind,
        version="",
        dockerfile_path=path,
        context_path=path.parent,
        config={"resolved_docker": own} if own else {},
        **given,
    )


def all_for(name, one_platform):
    """Return what a build of ``name`` is given when all of it agrees."""
    suffix = one_platform.replace("/", "-")
    return {
        "name": f"{name}:latest-{suffix}",
        "platform": one_platform,
        "TARGETPLATFORM": one_platform,
        "TARGETARCH": one_platform.split("/")[1],
        "BASE_IMAGE": f"panther_base_service:latest-{suffix}",
    }


@pytest.mark.parametrize(
    "order",
    [
        ["plain"],
        ["buildkit"],
        ["plain", "buildkit"],
        ["buildkit", "plain"],
        ["buildkit", "plain", "buildkit", "plain"],
    ],
    ids="-then-".join,
)
@pytest.mark.parametrize("machine", ["arm64", "x86_64"])
def test_each_build_has_the_one_platform_of_its_own_file(
    docker, tmp_path, monkeypatch, machine, order
):
    monkeypatch.setattr(platform, "machine", lambda: machine)
    own, target = (ARM, AMD) if machine == "arm64" else (AMD, ARM)

    names = [build(tmp_path, kind, settings(target)) for kind in order]

    platforms = {"plain": own, "buildkit": target}
    assert docker.builds == [all_for(kind, platforms[kind]) for kind in order]
    assert names == [one["name"] for one in docker.builds]


@pytest.mark.parametrize("before", ["plain", "buildkit"])
@pytest.mark.parametrize(
    "target, use_buildx",
    [(ARM, False), (ARM, True), (AMD, True)],
    ids=["the-machines", "the-machines-with-buildx", "another-with-buildx"],
)
def test_where_every_file_is_built_for_the_target_all_have_its_name(
    docker, tmp_path, target, use_buildx, before
):
    """A control: these names were right whatever was built before."""
    for kind in (before, "plain"):
        build(tmp_path, kind, settings(target, use_buildx))

    assert docker.builds == [all_for(before, target), all_for("plain", target)]


def test_a_service_with_buildx_of_its_own_leaves_the_next_build_its_platform(
    docker, tmp_path
):
    """Only its ``Dockerfile.buildkit`` needs BuildKit, not its ``Dockerfile``."""
    folder = dockerfile(tmp_path, "plain").parent
    (folder / "Dockerfile.buildkit").write_text(TEXTS["buildkit"])

    build(tmp_path, "plain", settings(), own={"use_buildx": True})
    build(tmp_path, "plain", settings())

    assert docker.builds == [all_for("plain", AMD), all_for("plain", ARM)]
    assert docker.with_buildx == ["plain:latest-linux-amd64"]


def test_a_build_whose_caller_names_the_image_has_its_own_files_arguments(
    docker, tmp_path
):
    """Shadow names its simulator's image itself and leaves the rest here."""
    build(tmp_path, "buildkit", settings())

    build(tmp_path, "plain", settings(), image_tag="plain:latest-linux-arm64")

    assert docker.builds[1] == all_for("plain", ARM)


class Service(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager."""

    def __init__(self, name, from_source=True, forced=False, config=None):
        super().__init__()
        self.implementation_name = self.service_name = name
        self.global_config = config or settings()
        self.service_config_to_test = ServiceConfig(
            implementation={"name": name, "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            build_from_source=from_source,
            docker=ServiceDockerOverrideConfig(force_build_docker_image=forced),
        )

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        """Drop the event: these tests read the images only."""


def prepare(folder, name, **given):
    """Prepare the service whose plugin folder has its own name; return its image."""
    service = Service(name, **given)
    service.prepare(
        SimpleNamespace(
            get_plugin=lambda plugin: SimpleNamespace(path=str(folder / plugin)),
            experiment_context=None,
        )
    )
    return service.docker_image_tag


def test_a_service_gets_its_machines_base_image_after_one_that_needs_buildkit(
    docker, tmp_path
):
    """The run uses the image under the name of the platform it was built for."""
    docker.images.add("panther_base_service:latest-linux-amd64")
    for kind in TEXTS:
        dockerfile(tmp_path, kind)

    used = [prepare(tmp_path, kind) for kind in ("buildkit", "plain", "plain")]

    assert used == [
        "buildkit-latest:latest-linux-amd64",
        "plain-latest:latest-linux-arm64",
        "plain-latest:latest-linux-arm64",
    ]
    base = all_for("panther_base_service", ARM)
    assert docker.builds == [
        all_for("buildkit-latest", AMD),
        base,
        all_for("plain-latest", ARM),
    ]


def test_a_prebuilt_image_without_a_dockerfile_is_found_after_one_that_needs_buildkit(
    docker, tmp_path
):
    """No file says that it needs BuildKit, so the machine's name is asked for."""
    dockerfile(tmp_path, "buildkit")
    (tmp_path / "no-file").mkdir()
    docker.images.update(
        {
            "panther_base_service:latest-linux-amd64",
            "no-file-latest:latest-linux-arm64",
        }
    )
    prepare(tmp_path, "buildkit")

    used = prepare(tmp_path, "no-file", from_source=False)

    assert used == "no-file-latest:latest-linux-arm64"


# --- an older image under the target's name -------------------------------------

BASE = "panther_base_service:latest-"
OLD, NEW = "plain-latest:latest-linux-amd64", "plain-latest:latest-linux-arm64"


@pytest.fixture
def warned():
    """The WARNING lines of every logger that say how to replace an image."""
    lines = []

    def warning(logger, message, *args, **kwargs):
        line = str(message) % args if args else str(message)
        if "docker rmi" in line:
            lines.append(line)

    with patch.object(logging.Logger, "warning", warning):
        yield lines


@pytest.mark.parametrize("both", [True, False], ids=["both-forced", "only-this-one"])
def test_a_run_that_keeps_an_older_image_says_so_once(docker, tmp_path, warned, both):
    """The image that a service forces is built, and the run uses the older one."""
    for kind in TEXTS:
        dockerfile(tmp_path, kind)
    docker.images.update(
        {f"{BASE}linux-amd64", "buildkit-latest:latest-linux-amd64", OLD}
    )

    prepare(tmp_path, "buildkit", forced=both)
    used = [prepare(tmp_path, "plain", forced=True) for _ in range(2)]

    assert used == [OLD, OLD]
    names = [one["name"] for one in docker.builds]
    assert names.count(NEW) == 1 and OLD not in names
    assert warned == [
        f"The run uses the image {OLD}, which was there before, and not {NEW}, "
        "which PANTHER builds now. To replace the old one, force a build with "
        "Buildx installed and the global docker.use_buildx: true, or remove it: "
        f"docker rmi {OLD}"
    ]


@pytest.mark.parametrize(
    "there, given, used, built",
    [
        ([OLD], {}, OLD, []),
        ([OLD, NEW], {}, OLD, []),
        ([], {"forced": True}, NEW, [f"{BASE}linux-arm64", NEW]),
        ([NEW], {"forced": True, "config": settings(ARM)}, NEW, [NEW]),
        ([OLD], {"forced": True, "config": settings(AMD, True)}, OLD, [OLD]),
        ([OLD], {"from_source": False, "forced": True}, OLD, []),
    ],
    ids=[
        "nothing-forced",
        "nothing-forced-and-both-there",
        "no-older-image",
        "the-machine-is-the-target",
        "with-buildx",
        "prebuilt",
    ],
)
def test_a_run_that_uses_what_it_built_or_builds_nothing_says_nothing(
    docker, tmp_path, warned, there, given, used, built
):
    dockerfile(tmp_path, "plain")
    target = given.get("config", settings()).docker.target_platform
    docker.images.update([BASE + target.replace("/", "-"), *there])

    assert prepare(tmp_path, "plain", **given) == used

    assert [one["name"] for one in docker.builds] == built
    assert warned == []

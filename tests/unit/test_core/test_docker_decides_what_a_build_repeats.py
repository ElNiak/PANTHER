"""PANTHER compares no image with its source files: Docker decides what to redo.

An image that is there under its name is used as it is, unless the
configuration forces a build. When the name is missing a build starts, also
when an older image was built from the same files, and Docker's build cache
decides which of its steps run again. ``no_docker_cache`` still turns that
cache off for a build.

A build without Buildx is for the machine's own platform and gives the image
that platform's name. An image is asked for under the target platform's name
first, and then under the machine's.

A build records nothing about its files or its build arguments. The list of
the images PANTHER built, ``~/.panther/docker_registry.json``, stays: ``panther
admin docker`` reads it. The record that earlier versions kept,
``~/.panther/docker_build_cache.json``, is deleted unread just before a build
starts, with a WARNING; a command that builds nothing leaves it.

The Docker daemon and the ``docker`` command are replaced; the builder and its
registry are real, under a temporary ``HOME``.
"""

import io
import json
import logging
import os
import platform
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest
from docker.errors import ImageNotFound

import panther.plugins.services as services_package
from panther.config.core.models.global_config import (
    DockerConfig,
    GlobalConfig,
    ServiceDockerOverrideConfig,
)
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder.caching.docker_registry import DockerRegistry
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.exceptions.fast_fail import DockerBuildException, PantherException

BUILDER_MODULE = "panther.core.docker_builder.docker_builder"
SUBPROCESS_RUN = f"{BUILDER_MODULE}.subprocess.run"
TOKEN = "token-canary-value"
IMAGE_ID = "sha256:abc123"
REPOSITORY = Path(__file__).parents[3]
MINIMAL_CONFIG = (
    REPOSITORY / "experiment-config/base/experiment_config_example_minimal.yaml"
)
needs_ivy = pytest.mark.skipif(
    not (
        REPOSITORY / "panther/plugins/services/testers/panther_ivy/config_schema.py"
    ).is_file(),
    reason="the panther_ivy submodule is not checked out",
)
PANTHER_IVY_BUILD = """
import io
import subprocess
import sys
from unittest.mock import MagicMock, patch
from docker.errors import ImageNotFound
from panther.cli.core.main import main

works = subprocess.CompletedProcess([], 0, "default", "")
builder = "panther.core.docker_builder.docker_builder"
client = MagicMock()

def build(*args, **kwargs):
    client.images.get.side_effect = None
    return MagicMock(
        stdout=io.StringIO(), stderr=io.StringIO(), **{"wait.return_value": 0}
    )

if "image-missing" in sys.argv:
    client.images.get.side_effect = ImageNotFound("none")
with (
    patch(f"{builder}.docker.from_env", return_value=client),
    patch(f"{builder}.subprocess.run", return_value=works),
    patch(f"{builder}.subprocess.Popen", side_effect=build),
    patch("sys.argv", ["panther", "ivy", "build"]),
):
    main()
"""


@pytest.fixture(autouse=True)
def build_logs_go_to_a_temporary_folder(tmp_path, monkeypatch):
    """A build outside an experiment writes its log to the current folder."""
    monkeypatch.chdir(tmp_path)


def docker_command(command, *args, **kwargs):
    """Answer the docker commands that look at a built image; others fail."""
    if command[:3] == ["docker", "images", "-q"]:
        return subprocess.CompletedProcess(command, 0, "abc123\n", "")
    if command[:3] == ["docker", "image", "inspect"]:
        answer = "[]" if "Layers" in command[-1] else "7"
        return subprocess.CompletedProcess(command, 0, answer, "")
    return subprocess.CompletedProcess(command, 1, "", "not available")


@pytest.fixture
def builder(real_docker_builder):
    """The real builder, whose daemon has every image it is asked for."""
    DockerBuilder.get_instance(global_config=settings())
    real_docker_builder.client.images.get.side_effect = None
    real_docker_builder.client.images.get.return_value = MagicMock()
    with patch(SUBPROCESS_RUN, side_effect=docker_command):
        yield real_docker_builder
    DockerBuilder.reset_singleton()


@pytest.fixture
def intel_machine(monkeypatch):
    """A machine of the default target platform: no build is for another one."""
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")


def settings(**fields):
    """Return a global config with the plain docker build and ``fields`` set."""
    defaults = {"force_build_docker_image": False, "use_buildx": False}
    return GlobalConfig(docker=DockerConfig(**{**defaults, **fields}))


def build(builder, folder, name="picoquic"):
    """Build an image called ``name`` from the one Dockerfile in ``folder``."""
    (folder / "Dockerfile").write_text("FROM ubuntu:22.04\n")
    return builder.build_image(
        impl_name=name,
        version="rfc9000",
        dockerfile_path=folder / "Dockerfile",
        context_path=folder,
        config={
            "commit": "abc123",
            "resolved_docker": {
                "build_args": {"GITHUB_TOKEN": TOKEN},
                "use_buildx": False,
            },
        },
    )


def built_tags(builder):
    """Return the tag of each build Docker was asked for, in order."""
    return [one.kwargs["tag"] for one in builder.client.images.build.call_args_list]


# --- a name that is missing ---------------------------------------------------


def test_a_missing_name_starts_a_build_whatever_older_image_has_its_files(
    builder, tmp_path
):
    """Same files, same arguments, another name: Docker builds it."""
    older = build(builder, tmp_path, name="older")
    missing = build(builder, tmp_path, name="missing")

    assert older != missing
    assert built_tags(builder) == [older, missing]
    builder.client.images.get.return_value.tag.assert_not_called()


# --- a name that is there, and the two settings that force a build ------------


class PicoquicLikeService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager."""

    def __init__(self, global_config):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = "picoquic_server"
        self.global_config = global_config
        self.service_config_to_test = ServiceConfig(
            implementation={"name": "picoquic", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
        )

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        """Drop the event: these tests read the builds only."""


@pytest.mark.parametrize(
    "fields, is_there, nocache_of_each_build",
    [
        ({}, True, []),
        ({}, False, [False]),
        ({"no_docker_cache": True}, True, []),
        ({"no_docker_cache": True}, False, [True]),
        ({"force_build_docker_image": True}, True, [False]),
        ({"force_build_docker_image": True, "no_docker_cache": True}, True, [True]),
    ],
    ids=[
        "used-unchecked",
        "missing",
        "used-with-no-docker-cache",
        "missing-with-no-docker-cache",
        "forced",
        "forced-with-no-docker-cache",
    ],
)
def test_a_service_image_is_built_when_its_name_is_missing_or_a_build_is_forced(
    builder, tmp_path, fields, is_there, nocache_of_each_build
):
    """The name decides, and the two docker settings keep their meaning."""

    def found(tag):
        if tag.startswith("picoquic") and not is_there:
            raise ImageNotFound(tag)
        return MagicMock()

    builder.client.images.get.side_effect = found
    (tmp_path / "picoquic.py").write_text("")
    (tmp_path / "Dockerfile").write_text("FROM panther_base_service\n")
    plugin_manager = SimpleNamespace(
        get_plugin=lambda name: SimpleNamespace(path=str(tmp_path / "picoquic.py")),
        experiment_context=None,
    )
    service = PicoquicLikeService(settings(**fields))

    service.prepare(plugin_manager)

    assert service.docker_image_tag.startswith("picoquic")
    builds = [
        one.kwargs
        for one in builder.client.images.build.call_args_list
        if one.kwargs["tag"] == service.docker_image_tag
    ]
    assert [kwargs["nocache"] for kwargs in builds] == nocache_of_each_build


# --- the two names an image is asked for under --------------------------------


class Daemon:
    """A Docker daemon that keeps its images, and the ``docker`` command."""

    def __init__(self):
        self.images = {}  # name -> id
        self.builds = []
        self.has_buildx = True
        self.buildx_version = "default\n"  # one that cannot be compared
        self.client = MagicMock()
        self.client.images.get.side_effect = self.get
        self.client.images.build.side_effect = self.build

    def have(self, *names):
        self.images.update({name: f"sha256:{name}" for name in names})

    def get(self, name_or_id):
        """Find an image by its name or its id; ``tag()`` gives it one more name."""
        image_id = self.images.get(name_or_id, name_or_id)
        if image_id not in self.images.values():
            raise ImageNotFound(name_or_id)
        image = MagicMock(id=image_id)
        image.tag.side_effect = lambda repository, tag: self.images.update(
            {f"{repository}:{tag}": image_id}
        )
        return image

    def add(self, name):
        self.builds.append(name)
        self.images[name] = f"sha256:build-{len(self.images)}-of-{name}"

    def build(self, **kwargs):
        self.add(kwargs["tag"])
        return MagicMock(id=self.images[kwargs["tag"]]), []

    def run(self, command, *args, **kwargs):
        """Every command works, ``docker buildx`` only where it is installed."""
        failed = command[:2] == ["docker", "buildx"] and not self.has_buildx
        asks_version = command[1:3] == ["buildx", "version"]
        answer = self.buildx_version if asks_version else "default\n"
        return subprocess.CompletedProcess(command, int(failed), answer, "")

    def popen(self, command, *args, **kwargs):
        """The Buildx build, which prints nothing and exits 0."""
        self.add(command[command.index("--tag") + 1])
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )

    def builds_of(self, one_run):
        """Return the names one run builds, with a builder of its own."""
        DockerBuilder.reset_singleton()
        self.builds.clear()
        one_run()
        return list(self.builds)


@pytest.fixture
def daemon(home, monkeypatch):
    """A daemon on an ARM machine."""
    DockerBuilder.reset_singleton()  # an earlier test of another file may leave one
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    fake = Daemon()
    with (
        patch(f"{BUILDER_MODULE}.docker.from_env", return_value=fake.client),
        patch(SUBPROCESS_RUN, side_effect=fake.run),
        patch(f"{BUILDER_MODULE}.subprocess.Popen", side_effect=fake.popen),
    ):
        yield fake
    DockerBuilder.reset_singleton()


PLAIN = "FROM panther_base_service\n"
NEEDS_BUILDKIT = "FROM panther_base_service\nARG TARGETARCH\n"
MACHINE, TARGET = "linux-arm64", "linux-amd64"
BASE = "panther_base_service:latest-"
SERVICE = "picoquic-latest:latest-"


def plugins_in(folders):
    """Return a plugin manager that knows the folder of each service."""
    return SimpleNamespace(
        get_plugin=lambda name: SimpleNamespace(path=str(folders[name])),
        experiment_context=None,
    )


def prepared(folder, service_docker=None, from_source=True, **fields):
    """Prepare one service for linux/amd64 and return it."""
    if not (folder / "Dockerfile").exists():
        (folder / "Dockerfile").write_text(PLAIN)
    service = PicoquicLikeService(settings(target_platform="linux/amd64", **fields))
    service.service_config_to_test.build_from_source = from_source
    service.service_config_to_test.docker = service_docker
    service.prepare(plugins_in({"picoquic": folder}))
    return service


@pytest.fixture(params=["use_buildx-false", "no-buildx-installed"])
def without_buildx(request, daemon):
    """The two ways to a build for the machine's platform, as docker settings."""
    daemon.has_buildx = request.param == "use_buildx-false"
    return {"use_buildx": not daemon.has_buildx}


@pytest.mark.parametrize("target", ["linux/arm64", "linux/amd64"])
@pytest.mark.parametrize("dockerfiles", [[PLAIN], [NEEDS_BUILDKIT, PLAIN]])
@pytest.mark.parametrize(
    "fields",
    [{}, {"no_docker_cache": True}, {"force_build_docker_image": True}],
    ids=["not-forced", "no-docker-cache", "forced"],
)
def test_a_second_run_builds_a_service_image_again_only_when_a_setting_says_so(
    daemon, tmp_path, target, dockerfiles, fields
):
    """Also for a platform other than the machine's, which a plain build ignores.

    A Dockerfile that needs BuildKit is built for the target platform, and any
    other one for the machine's: each image has the name of its own platform,
    whichever file was built before it. ``no_docker_cache`` alone builds again
    what is there only under the name of the machine's platform.
    """
    folders = {}
    for number, text in enumerate(dockerfiles):
        folder = tmp_path / f"service{number}"
        folder.mkdir()
        (folder / "Dockerfile").write_text(text)
        folders[folder.name] = folder
    used = []

    def one_run():
        used.clear()
        for name in folders:
            service = PicoquicLikeService(settings(target_platform=target, **fields))
            service.implementation_name = name
            service.prepare(plugins_in(folders))
            used.append(service.docker_image_tag)

    first = daemon.builds_of(one_run)
    second = daemon.builds_of(one_run)

    assert len(set(first)) == 1 + len(dockerfiles)  # the base image, each service
    assert set(used) < set(first)
    again = []
    if "force_build_docker_image" in fields:
        again = first
    elif "no_docker_cache" in fields:
        again = [name for name in first if not name.endswith(target.replace("/", "-"))]
    assert second == again


@pytest.mark.parametrize("from_source", [True, False], ids=["source", "prebuilt"])
@pytest.mark.parametrize(
    "there, used",
    [([TARGET], TARGET), ([MACHINE], MACHINE), ([MACHINE, TARGET], TARGET)],
    ids=["target", "machine", "both"],
)
def test_the_image_for_the_target_is_used_and_else_the_one_for_the_machine(
    daemon, tmp_path, without_buildx, there, used, from_source
):
    daemon.have(*(name + suffix for name in (BASE, SERVICE) for suffix in there))

    service = prepared(tmp_path, from_source=from_source, **without_buildx)

    assert service.docker_image_tag == SERVICE + used
    assert daemon.builds == []


def test_a_missing_prebuilt_image_is_named_as_both(daemon, tmp_path, without_buildx):
    with pytest.raises(DockerBuildException) as error:
        prepared(tmp_path, from_source=False, **without_buildx)

    assert f"'{SERVICE}{TARGET}' is not present locally" in str(error.value)
    assert f"nor is '{SERVICE}{MACHINE}'" in str(error.value)
    assert daemon.builds == []


@pytest.mark.parametrize("dockerfile", [NEEDS_BUILDKIT, None])
def test_a_prebuilt_image_has_one_name_or_no_dockerfile(daemon, tmp_path, dockerfile):
    """A file that needs BuildKit is built for the target only.

    A plugin folder without a Dockerfile, which only a service with a prebuilt
    image can have, draws no warning.
    """
    if dockerfile is not None:
        (tmp_path / "Dockerfile").write_text(dockerfile)
    daemon.have(SERVICE + MACHINE)
    service = PicoquicLikeService(settings(target_platform="linux/amd64"))
    service.service_config_to_test.build_from_source = False
    builder = DockerBuilder.get_instance(global_config=service.global_config)

    with patch.object(builder.logger, "warning") as warned:
        if dockerfile is None:
            service.prepare(plugins_in({"picoquic": tmp_path}))
            assert service.docker_image_tag == SERVICE + MACHINE
        else:
            with pytest.raises(DockerBuildException, match="not present") as error:
                service.prepare(plugins_in({"picoquic": tmp_path}))
            assert MACHINE not in str(error.value)

    assert "Dockerfile not found" not in str(warned.call_args_list)


@pytest.mark.parametrize(
    "there, used",
    [
        (["with-flags-" + MACHINE], "with-flags-" + MACHINE),
        ([MACHINE], MACHINE),
        ([TARGET, "with-flags-" + MACHINE], TARGET),
        (["with-flags-" + TARGET, TARGET], "with-flags-" + TARGET),
    ],
    ids=["flags-machine", "plain-machine", "plain-target-first", "flags-target"],
)
def test_a_prebuilt_image_without_gdbs_flags_serves_under_both_names(
    daemon, tmp_path, without_buildx, there, used
):
    """The plain image for the target comes before any image for the machine."""
    names = {
        prefix
        + suffix: DockerBuilder.get_instance().generate_image_tag(
            "picoquic",
            "",
            "latest",
            target_platform=suffix.replace("-", "/"),
            debug_cflags=flags,
        )
        for prefix, flags in (("", ""), ("with-flags-", "-g -O0"))
        for suffix in (MACHINE, TARGET)
    }
    names = {
        key: name.replace("picoquic:", "picoquic-latest:")
        for key, name in names.items()
    }
    daemon.have(*(names[key] for key in there))

    with patch.object(PicoquicLikeService, "_gdb_compile_flags", return_value="-g -O0"):
        service = prepared(tmp_path, from_source=False, **without_buildx)

    assert service.docker_image_tag == names[used]


@pytest.mark.parametrize(
    "there, builds",
    [
        ([], [BASE + MACHINE, SERVICE + MACHINE]),
        ([BASE + TARGET], [BASE + MACHINE, SERVICE + MACHINE]),
        ([BASE + MACHINE], [SERVICE + MACHINE]),
        ([BASE + TARGET, BASE + MACHINE], [SERVICE + MACHINE]),
        ([BASE + TARGET, SERVICE + TARGET], []),
        ([BASE + TARGET, SERVICE + MACHINE], []),
    ],
    ids=[
        "nothing",
        "base-for-the-target",
        "base-for-the-machine",
        "both-bases",
        "all-for-the-target",
        "base-for-the-target-service-for-the-machine",
    ],
)
def test_a_service_build_for_the_machine_finds_the_machines_base_image(
    daemon, tmp_path, without_buildx, there, builds
):
    """The base image for the machine is built for a service build that starts."""
    daemon.have(*there)

    prepared(tmp_path, **without_buildx)

    assert daemon.builds == builds


def test_a_build_after_a_file_that_needs_buildkit_has_its_own_platforms_name(
    daemon, tmp_path
):
    """An image is named after its own file, whichever file was built before.

    The second service's plain file gives the machine's name, which the run
    uses, and its build starts from the machine's base image, built for it. A
    second run finds each image under the name it has.
    """
    folders = {"kit": tmp_path / "kit", "plain": tmp_path / "plain"}
    for name, text in (("kit", NEEDS_BUILDKIT), ("plain", PLAIN)):
        folders[name].mkdir()
        (folders[name] / "Dockerfile").write_text(text)
    daemon.have(BASE + TARGET)
    used = []

    def one_run():
        for name in folders:
            service = PicoquicLikeService(settings(target_platform="linux/amd64"))
            service.implementation_name = name
            service.prepare(plugins_in(folders))
            used.append(service.docker_image_tag)

    kit, plain = f"kit-latest:latest-{TARGET}", f"plain-latest:latest-{MACHINE}"
    assert daemon.builds_of(one_run) == [kit, BASE + MACHINE, plain]
    assert daemon.builds_of(one_run) == []
    assert used == [kit, plain] * 2


@pytest.mark.parametrize("setting", ["force_build_docker_image", "no_docker_cache"])
def test_a_services_own_setting_builds_the_machines_image_again(
    daemon, tmp_path, without_buildx, setting
):
    daemon.have(BASE + MACHINE, SERVICE + MACHINE)

    prepared(
        tmp_path,
        service_docker=ServiceDockerOverrideConfig(**{setting: True}),
        **without_buildx,
    )

    assert daemon.builds == [SERVICE + MACHINE]


def test_a_forced_build_for_the_machine_leaves_the_run_the_targets_image(
    daemon, tmp_path, without_buildx
):
    """The run asks Docker for the target platform, which that image is for."""
    daemon.have(BASE + TARGET, SERVICE + TARGET)

    service = prepared(tmp_path, force_build_docker_image=True, **without_buildx)

    assert daemon.builds == [BASE + MACHINE, SERVICE + MACHINE]
    assert service.docker_image_tag == SERVICE + TARGET


@pytest.mark.parametrize("there", [[], [MACHINE]], ids=["nothing", "machine"])
def test_a_run_that_forces_nothing_asks_for_the_targets_image_once(
    daemon, tmp_path, without_buildx, there
):
    daemon.have(*(name + suffix for name in (BASE, SERVICE) for suffix in there))

    service = prepared(tmp_path, **without_buildx)

    asked = [one.args[0] for one in daemon.client.images.get.call_args_list]
    assert asked.count(SERVICE + TARGET) == 1
    assert service.docker_image_tag == SERVICE + MACHINE


# --- an image that this run has built ------------------------------------------


@pytest.mark.parametrize(
    "fields, own",
    [
        ({"force_build_docker_image": True}, {}),
        ({"no_docker_cache": True}, {}),
        ({"force_build_docker_image": True}, {"force_build_docker_image": False}),
    ],
    ids=["forced", "no-docker-cache", "forced-but-for-the-service"],
)
@pytest.mark.parametrize("target", ["linux/arm64", "linux/amd64"])
def test_a_run_that_forces_builds_builds_each_image_once(
    daemon, tmp_path, without_buildx, target, fields, own
):
    """A plain build gives the machine's name, whatever the target platform is.

    So the list of the images this run has built is asked for that name, for the
    base image and for the service's own.
    """
    (tmp_path / "Dockerfile").write_text(PLAIN)
    fields = {**without_buildx, **fields, "target_platform": target}
    used = []

    for _server_client_and_a_later_test in range(3):
        service = PicoquicLikeService(settings(**fields))
        service.service_config_to_test.docker = ServiceDockerOverrideConfig(**own)
        service.prepare(plugins_in({"picoquic": tmp_path}))
        used.append(service.docker_image_tag)

    assert daemon.builds == [BASE + MACHINE, SERVICE + MACHINE]
    assert used == [SERVICE + MACHINE] * 3


def test_each_service_of_a_forced_run_goes_on_with_the_targets_image(
    daemon, tmp_path, without_buildx
):
    """Also a service whose image this run has built already, for the machine."""
    daemon.have(BASE + TARGET, SERVICE + TARGET)
    fields = {**without_buildx, "force_build_docker_image": True}

    services = [prepared(tmp_path, **fields) for _ in "ab"]

    assert daemon.builds == [BASE + MACHINE, SERVICE + MACHINE]
    assert [one.docker_image_tag for one in services] == [SERVICE + TARGET] * 2


@pytest.mark.parametrize("gone", [BASE, SERVICE], ids=["base", "service"])
def test_an_image_this_run_built_is_built_again_once_docker_has_lost_it(
    daemon, tmp_path, without_buildx, gone
):
    """The list says that a build ended, and Docker whether the image is there."""
    fields = {**without_buildx, "force_build_docker_image": True}
    prepared(tmp_path, **fields)
    del daemon.images[gone + MACHINE]

    prepared(tmp_path, **fields)

    assert daemon.builds == [BASE + MACHINE, SERVICE + MACHINE, gone + MACHINE]


def test_a_run_that_forces_builds_builds_an_image_once_whatever_comes_between(
    daemon, tmp_path
):
    """Also after a file that needs BuildKit: the list has the name it asks for."""
    folders = {name: tmp_path / name for name in ("plain", "kit")}
    for name, text in (("plain", PLAIN), ("kit", NEEDS_BUILDKIT)):
        folders[name].mkdir()
        (folders[name] / "Dockerfile").write_text(text)
    daemon.have(BASE + TARGET)
    used = []

    for name in ("plain", "kit", "plain"):
        fields = {"target_platform": "linux/amd64", "no_docker_cache": True}
        service = PicoquicLikeService(settings(**fields))
        service.implementation_name = name
        service.prepare(plugins_in(folders))
        used.append(service.docker_image_tag)

    plain, kit = f"plain-latest:latest-{MACHINE}", f"kit-latest:latest-{TARGET}"
    assert used == [plain, kit, plain]
    assert daemon.builds == [BASE + MACHINE, plain, kit]


class Localhost(StagedDockerMixin):
    """The attributes build_base_service_image() reads from its environment."""

    def __init__(self, global_config):
        super().__init__()
        self.global_config = global_config


def localhost_of_a_new_run(global_config):
    """Return an environment of a run that has built no image yet."""
    StagedDockerMixin.reset_base_image_flag()
    return Localhost(global_config)


@pytest.mark.parametrize("target", ["linux/arm64", "linux/amd64"])
@pytest.mark.parametrize(
    "service_text", [PLAIN, NEEDS_BUILDKIT], ids=["after-plain", "after-buildkit"]
)
@pytest.mark.parametrize(
    "fields, is_built_again",
    [
        ({}, False),
        ({"no_docker_cache": True}, True),
        ({"force_build_docker_image": True}, True),
        ({"use_buildx": True}, True),
    ],
    ids=["not-forced", "no-docker-cache", "forced", "with-buildx"],
)
def test_a_second_run_uses_localhosts_base_image_unless_a_setting_builds_it(
    daemon, tmp_path, target, service_text, fields, is_built_again
):
    """The first run finds no such name and builds it; both give that name.

    It is the machine's, whether the service's file built before needs BuildKit
    or not. With Buildx it is the target's, a build starts at every run, and
    Docker's cache makes it short.
    """
    (tmp_path / "Dockerfile").write_text(service_text)
    given = []

    def one_run():
        environment = localhost_of_a_new_run(
            settings(**{"target_platform": target, **fields})
        )
        DockerBuilder.get_instance(global_config=environment.global_config).build_image(
            impl_name="a-service",
            version="",
            dockerfile_path=tmp_path / "Dockerfile",
            context_path=tmp_path,
            config={},
        )
        assert len(daemon.builds) == 1
        daemon.builds.clear()
        given.extend(environment.build_base_service_image(None) for _ in "ab")

    first = daemon.builds_of(one_run)
    second = daemon.builds_of(one_run)

    suffix = target.replace("/", "-") if "use_buildx" in fields else MACHINE
    assert first == [f"localhost_single_container-v1:latest-{suffix}"]
    assert second == (first if is_built_again else [])
    assert given == first * 4


@pytest.mark.parametrize("image", ["a-service", "services-base", "localhosts-base"])
def test_an_edited_dockerfile_is_built_only_when_a_run_forces_it(
    daemon, tmp_path, monkeypatch, without_buildx, image
):
    """The image that is there under the machine's name is used unchecked."""
    service, bases = tmp_path / "service", tmp_path / "bases"
    for folder in (service, bases):
        folder.mkdir()
        (folder / "Dockerfile").write_text(PLAIN)
    monkeypatch.setattr(services_package, "__file__", str(bases / "a.py"))

    def one_run(**fields):
        fields = {**without_buildx, **fields}
        if image != "localhosts-base":
            return prepared(service, **fields).docker_image_tag
        config = settings(target_platform="linux/amd64", **fields)
        return localhost_of_a_new_run(config).build_base_service_image(None)

    first = daemon.builds_of(one_run)
    edited = service if image == "a-service" else bases
    (edited / "Dockerfile").write_text(PLAIN + "RUN true\n")
    after_the_edit = daemon.builds_of(one_run)
    forced = daemon.builds_of(lambda: one_run(force_build_docker_image=True))

    assert first[-1].endswith(MACHINE)
    assert after_the_edit == []
    assert forced == first
    assert one_run() == first[-1]


def test_a_missing_prebuilt_service_leaves_localhosts_image_its_name(daemon, tmp_path):
    """Asking for a service's image leaves nothing of its file in the builder.

    That file needs BuildKit. Localhost's base image, asked for by a later test
    of the process, has the machine's name all the same.
    """
    (tmp_path / "Dockerfile").write_text(NEEDS_BUILDKIT)
    there = f"localhost_single_container-v1:latest-{MACHINE}"
    daemon.have(there)
    with pytest.raises(DockerBuildException, match="not present"):
        prepared(tmp_path, from_source=False)

    environment = Localhost(settings(target_platform="linux/amd64"))

    assert environment.build_base_service_image(None) == there
    assert daemon.builds == []


def test_a_builder_that_cannot_be_made_is_a_failed_localhost_build():
    """A guard: the two events are the same without the look-up."""
    environment = Localhost(settings())
    environment.emit_docker_build_started = events = MagicMock()
    environment.emit_docker_build_completed = events.completed

    with patch.object(DockerBuilder, "get_instance", side_effect=OSError("no home")):
        with pytest.raises(OSError, match="no home"):
            environment.build_base_service_image(None)

    name = "localhost_single_container_v1"
    assert events.mock_calls == [
        call("panther/plugins/services/Dockerfile", name),
        call.completed(name, False, "no home"),
    ]


# --- what a build leaves on disk ----------------------------------------------


def test_a_build_records_neither_its_files_nor_its_arguments(builder, tmp_path, home):
    """No record of the comparison is written, and no secret argument is."""
    tag = build(builder, tmp_path)

    received = builder.client.images.build.call_args.kwargs["buildargs"]
    assert received["GITHUB_TOKEN"] == TOKEN
    left = {path.name: path.read_text() for path in (home / ".panther").iterdir()}
    assert "docker_build_cache.json" not in left
    assert tag in left["docker_registry.json"]
    assert not [name for name, text in left.items() if TOKEN in text]


@pytest.mark.parametrize(
    "fields, is_listed",
    [
        (None, False),
        ({}, True),
        ({"force_build_docker_image": True}, False),
        ({"no_docker_cache": True}, False),
    ],
    ids=["no-config", "not-forced", "forced", "no-docker-cache"],
)
def test_a_built_image_is_listed_unless_the_config_forces_builds(
    builder, tmp_path, fields, is_listed
):
    """``panther admin docker`` finds the image by its id, with its size.

    ``panther ivy`` has no config, and lists nothing.
    """
    if fields is None:
        builder.global_config = None
    else:
        DockerBuilder.get_instance(global_config=settings(**fields))

    tag = build(builder, tmp_path)

    listed = builder.docker_registry.registry["resources"]
    assert list(listed) == ([IMAGE_ID] if is_listed else [])
    if is_listed:
        assert listed[IMAGE_ID].name == tag
        assert listed[IMAGE_ID].resource_type.value == "image"
        assert listed[IMAGE_ID].metadata["size_bytes"] == 7


def test_a_start_and_a_build_without_a_config_load_no_registry(daemon, tmp_path):
    """``panther ivy`` has no config: a damaged list reaches none of its output.

    The registry says so when it is loaded, as the last build shows.
    """
    lines = []

    def info(logger, message, *args, **kwargs):
        if "registry initialized" in str(message):
            lines.append(message)

    with patch.object(logging.Logger, "info", info):
        DockerBuilder.get_instance(global_config=settings())
        DockerBuilder.reset_singleton()
        build(DockerBuilder.get_instance(global_config=None), tmp_path)
        assert len(daemon.builds) == 1
        assert lines == []

        build(DockerBuilder.get_instance(global_config=settings()), tmp_path)
        assert len(lines) == 1


@pytest.mark.parametrize("cannot_be", ["made", "saved"])
def test_a_registry_that_fails_leaves_the_build_as_it_is_with_one_warning(
    intel_machine, builder, tmp_path, home, cannot_be, monkeypatch
):
    # Says once that Buildx is missing, which is no matter of the registry
    builder.get_effective_build_platform()
    if cannot_be == "made":
        (home / "a-file").write_text("")
        monkeypatch.setenv("HOME", str(home / "a-file"))
    else:
        listed = home / ".panther" / "docker_registry.json"
        listed.symlink_to(home / "no-such-folder" / listed.name)
    warned, erred = MagicMock(), MagicMock()

    with (
        patch.object(builder.logger, "warning", warned),
        patch.object(builder.logger, "error", erred),
        patch.object(DockerRegistry, "logger", MagicMock(warning=warned, error=erred)),
    ):
        tag = build(builder, tmp_path)

    assert built_tags(builder) == [tag]
    assert warned.call_count == 1
    erred.assert_not_called()


@needs_ivy
def test_a_damaged_registry_leaves_the_output_of_panther_ivy_pure_json(tmp_path):
    """The image is there, so nothing is built and the output is the result."""
    (tmp_path / ".panther").mkdir()
    (tmp_path / ".panther" / "docker_registry.json").write_text('{"resources": {')

    done = subprocess.run(
        [sys.executable, "-c", PANTHER_IVY_BUILD],
        env={**os.environ, "HOME": str(tmp_path), "PYTHONPATH": str(REPOSITORY)},
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert json.loads(done.stdout)["status"] == "success", done.stderr


# --- the record that earlier versions kept -------------------------------------

RECORD = "docker_build_cache.json"


@pytest.fixture
def record(home):
    """The file an earlier version left. It cannot be opened, only deleted."""
    path = home / ".panther" / RECORD
    path.parent.mkdir(exist_ok=True)
    leave_record(path)
    return path


def leave_record(path):
    """Write the file as an earlier version does, with a secret in clear."""
    path.write_text(json.dumps({"old": {"build_args": {"GITHUB_TOKEN": TOKEN}}}))
    path.chmod(0)


@pytest.fixture
def said():
    """The WARNING lines of every logger that name the record."""
    lines = []

    def warning(logger, message, *args, **kwargs):
        line = str(message) % args if args else str(message)
        if RECORD in line:
            lines.append(line)

    with patch.object(logging.Logger, "warning", warning):
        yield lines


def build_from(folder, dockerfile, **fields):
    """Build one image with the real builder, by Buildx for NEEDS_BUILDKIT."""
    (folder / "Dockerfile").write_text(dockerfile)
    fields = {"target_platform": "linux/amd64", **fields}
    config = settings(use_buildx=dockerfile == NEEDS_BUILDKIT, **fields)
    return DockerBuilder.get_instance(global_config=config).build_image(
        impl_name="picoquic",
        version="",
        dockerfile_path=folder / "Dockerfile",
        context_path=folder,
        config={},
    )


def standard_build(daemon, folder):
    build_from(folder, PLAIN)


def buildx_build(daemon, folder):
    build_from(folder, NEEDS_BUILDKIT)


def localhosts_own_build(daemon, folder):
    """Build the image of Localhost's generated Dockerfile, without the builder."""
    environment = Localhost(settings())
    environment.execute_command = lambda command, **kwargs: daemon.add(command[3])
    environment.build_environment_image(folder / "Dockerfile", "localhost:latest")


@pytest.mark.parametrize(
    "start",
    [standard_build, buildx_build, localhosts_own_build],
    ids=lambda f: f.__name__,
)
def test_a_build_first_deletes_the_record_of_an_earlier_version_and_says_so(
    daemon, tmp_path, record, said, monkeypatch, start
):
    """Whenever it is there: an older version may start a new one in between."""
    there_at_each_build = []
    add = daemon.add

    def look_and_add(name):
        there_at_each_build.append(record.exists())
        add(name)

    monkeypatch.setattr(daemon, "add", look_and_add)

    start(daemon, tmp_path)
    assert not record.exists()
    assert len(said) == 1
    start(daemon, tmp_path)
    assert len(said) == 1
    leave_record(record)
    start(daemon, tmp_path)

    assert there_at_each_build == [False, False, False]
    assert len(said) == 2
    for line in said:
        assert line.startswith(f"Deleted {record}")
        assert "earlier versions" in line
        assert "no longer used" in line
        assert "in clear text" in line
        assert TOKEN not in line


@pytest.mark.parametrize(
    "missing", ["the-file", "its-folder", "the-home-folder", "a-home-at-all"]
)
def test_a_build_that_finds_no_record_says_nothing(
    daemon, tmp_path, said, monkeypatch, missing
):
    """A guard: no line, no folder made and no build stopped for it."""
    build_from(tmp_path, PLAIN, force_build_docker_image=True)
    home = tmp_path / "another-home"
    if missing == "its-folder":
        home.mkdir()
    elif missing == "the-home-folder":
        home.write_text("")
    if missing == "a-home-at-all":
        monkeypatch.setattr(Path, "home", MagicMock(side_effect=RuntimeError("none")))
    elif missing != "the-file":
        monkeypatch.setenv("HOME", str(home))

    build_from(tmp_path, PLAIN, force_build_docker_image=True)

    assert len(daemon.builds) == 2
    assert said == []
    assert not (home / ".panther").exists()


def test_a_record_that_cannot_be_deleted_leaves_the_build_as_it_is(
    daemon, tmp_path, record, said, monkeypatch
):
    unlink = Path.unlink

    def refuse(path, *args, **kwargs):
        if path.name == RECORD:
            raise PermissionError(13, "Permission denied", str(path))
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)

    build_from(tmp_path, PLAIN)

    assert record.exists()
    assert len(daemon.builds) == 1
    assert len(said) == 1
    assert said[0].startswith(f"Could not delete {record}")
    assert "in clear text" in said[0]
    assert "Permission denied" in said[0]
    assert TOKEN not in said[0]


@pytest.mark.parametrize("target", ["a-file", "a-folder", "nothing"])
def test_only_the_link_goes_when_the_record_is_one(
    daemon, tmp_path, home, said, target
):
    """The line says so: the file it names is still there, with what it holds."""
    kept = tmp_path / "kept"
    if target == "a-file":
        kept.write_text(TOKEN)
    elif target == "a-folder":
        kept.mkdir()
    link = home / ".panther" / RECORD
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(kept)

    build_from(tmp_path, PLAIN)

    assert not os.path.lexists(link)
    assert kept.exists() == (target != "nothing")
    assert len(daemon.builds) == 1
    assert len(said) == 1
    assert said[0].startswith(f"Deleted the link {link}")
    assert "is left as it is" in said[0]


def test_a_folder_of_the_records_name_stays(daemon, tmp_path, home, said):
    folder = home / ".panther" / RECORD
    folder.mkdir(parents=True)

    build_from(tmp_path, PLAIN)

    assert folder.is_dir()
    assert len(daemon.builds) == 1
    assert len(said) == 1
    assert said[0].startswith(f"{folder} is a folder")


@pytest.mark.parametrize("refused_for", ["no-client", "no-dockerfile", "an-old-buildx"])
def test_a_build_that_does_not_start_leaves_the_record(
    daemon, tmp_path, record, said, refused_for
):
    """Nothing opens it either, as the builder's start did in earlier versions.

    The file cannot be opened, so that attempt drew a WARNING with its name.
    """
    dockerfile = PLAIN
    if refused_for == "no-client":
        DockerBuilder.get_instance(global_config=settings()).client = None
    elif refused_for == "no-dockerfile":
        tmp_path = tmp_path / "missing"
        tmp_path.mkdir()
    else:
        dockerfile = NEEDS_BUILDKIT
        daemon.buildx_version = "github.com/docker/buildx v0.16.2 3f1f6d1\n"

    with pytest.raises(PantherException):
        if refused_for == "no-dockerfile":
            DockerBuilder.get_instance(global_config=settings()).build_image(
                "picoquic", "", tmp_path / "Dockerfile", tmp_path, {}
            )
        else:
            build_from(tmp_path, dockerfile)

    assert daemon.builds == []
    assert record.exists()
    assert said == []


def test_an_image_that_is_there_leaves_the_record(daemon, tmp_path, record, said):
    """A start, the list of images and each look-up only read."""
    daemon.have(BASE + TARGET, SERVICE + TARGET)
    daemon.have(f"localhost_single_container-v1:latest-{MACHINE}")
    DockerRegistry()

    assert prepared(tmp_path).docker_image_tag == SERVICE + TARGET
    assert prepared(tmp_path, from_source=False).docker_image_tag == SERVICE + TARGET
    Localhost(settings()).build_base_service_image(None)

    assert daemon.builds == []
    assert record.exists()
    assert said == []


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(
            ["-m", "panther", "config", "validate", "--config", str(MINIMAL_CONFIG)],
            marks=needs_ivy,
        ),
        ["-c", PANTHER_IVY_BUILD],
    ],
    ids=["config-validate", "panther-ivy-with-its-image-there"],
)
def test_a_command_that_builds_nothing_leaves_the_record(tmp_path, record, command):
    done = subprocess.run(
        [sys.executable, *command],
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(record.parent.parent),
            "PYTHONPATH": str(REPOSITORY),
            "DOCKER_HOST": "unix:///nonexistent.sock",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert record.exists()
    assert RECORD not in done.stdout + done.stderr


@needs_ivy
def test_panther_ivy_prints_only_its_result_when_it_builds(tmp_path, record):
    """The record is gone, so it built. Its WARNING is on stderr."""
    done = subprocess.run(
        [sys.executable, "-c", PANTHER_IVY_BUILD, "image-missing"],
        cwd=tmp_path,
        env={
            **os.environ,
            "HOME": str(record.parent.parent),
            "PYTHONPATH": str(REPOSITORY),
        },
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert json.loads(done.stdout)["status"] == "success", done.stderr
    assert not record.exists()
    assert done.stderr.count(f"Deleted {record}") == 1

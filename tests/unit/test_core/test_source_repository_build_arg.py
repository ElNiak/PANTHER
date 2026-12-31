"""A service's ``source_repository`` reaches the image build and the image tag.

Unset, the build arguments and the tag are what they were. Set, both build
paths pass ``SOURCE_REPOSITORY`` and end the tag with a short hash of the URL,
and the service manager expects the tag the builder builds. A
``SOURCE_REPOSITORY`` in the user build arguments counts the same way; a blank
or non-str value counts as unset, and surrounding whitespace is stripped. A
service whose build file does not declare it gets a WARNING that it has no
effect. The builders here keep their image cache and registry under a temporary
``HOME``.

The fourteen QUIC IUT Dockerfiles named below, each of which clones its IUT,
declare ``ARG SOURCE_REPOSITORY`` with the URL they cloned before, in the
stage that clones, and run ``git clone -- "${SOURCE_REPOSITORY}" <dir>``
there, read from the parsed shell script of each RUN. From another
repository, a failed checkout fails the clone's RUN, and lsquic's buildkit
file neither restores nor saves its cmake cache. In each of the fourteen
files, RUN by RUN, the commands whose failure alone leaves their RUN at 0
are exactly the listed ones for a dependency list of one entry (every
shipped version config has one), among the commands the check reads. The
check approximates Docker and sh and claims no exact boundary of where it
differs: it takes an instruction as a
RUN only when its text starts with ``RUN`` once backslash continuations are
joined, so a heredoc, an ``ONBUILD RUN``, an exec-form ``RUN [...]``, a
keyword in another case or a continuation under an ``escape`` directive is
read differently from Docker, and ``Script`` names where its evaluator
differs from sh. No QUIC IUT Dockerfile uses those instruction forms; the
fourteen files' only command substitutions are the dependency loop's
``DEP_x=$(...)`` assignments and lsquic/Dockerfile's
``DEB_ARCH=$(dpkg --print-architecture)``. The check skips assignments, so a
failed command inside one is not checked there; an empty ``DEB_ARCH`` stops
the build in the Go step's ``case``.
``sanitize_docker_tag`` keeps a long part after ``:`` whole, past
``MAX_TAG_LENGTH``.

Both lsquic files install the Go that BoringSSL's build needs, read from the
parsed script of the RUN that fetches it: the archive from go.dev, for the
image's architecture (``dpkg --print-architecture`` in the plain file,
BuildKit's ``TARGETARCH`` in the buildkit one), is checked against go.dev's
sha256 and unpacked before BoringSSL's clone, with its bin first on the
PATH. The RUN's architecture ``case`` itself is run by ``sh`` for each
architecture, and only its arms set the Go architecture and sha256; the RUN
is also run by ``sh`` up to its curl, with stub programs, so the case's
choice is shown to reach the URL. The buildkit file's BoringSSL cmake names
the unpacked go, and only the buildkit file asks the builder for a BuildKit
build.

quic_go's buildkit file installs the Go its build needs the same way, for
BuildKit's ``TARGETARCH``, before the RUN that builds the server, with its
bin first on the PATH.

Neither quiche file fetches a CMake of its own: quiche's BoringSSL build takes
the cmake the base image installs from the distribution, for the image's own
architecture, and only quiche's buildkit file asks for a BuildKit build.

Neither quinn file fetches a CMake of its own, or runs wget, which the base
image's default final stage (``minimal``) does not install; only quinn's
buildkit file asks for a BuildKit build.
"""

import hashlib
import io
import logging
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import docker.errors
import pytest

from panther.config.core.models.global_config import DockerConfig, GlobalConfig
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.docker_builder.tag_generator import (
    MAX_TAG_LENGTH,
    declared_build_args,
    sanitize_docker_tag,
)
from tests._dockerfile_text import dockerfile_instructions

FORK = "https://github.com/someone/picoquic-fork.git"
OTHER_FORK = "https://github.com/someone-else/picoquic-fork.git"
FORK_SUFFIX = "-src" + hashlib.sha256(FORK.encode("utf-8")).hexdigest()[:8]

# The Docker command line is replaced at the subprocess boundary only.
SUBPROCESS_RUN = "panther.core.docker_builder.docker_builder.subprocess.run"
SUBPROCESS_POPEN = "panther.core.docker_builder.docker_builder.subprocess.Popen"
DOCKER_MODULE = "panther.core.docker_builder.docker_builder.docker"
MIXIN_BUILDER = (
    "panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin."
    "DockerBuilder"
)
LAZY_BUILDER = "panther.core.docker_builder.docker_builder.DockerBuilder"
BASE_IMAGE = "panther_base_service"
# Read at import, before any fixture sets a temporary HOME.
DEVELOPER_HOME = Path.home()


class FakeDockerCli:
    """The ``docker`` command line: records each call, buildx on or off."""

    def __init__(self, buildx_available):
        self.buildx_available = buildx_available
        self.calls = []

    def run(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        if not self.buildx_available:
            return subprocess.CompletedProcess(cmd, 1, "", "buildx: not found")
        return subprocess.CompletedProcess(cmd, 0, "default\n", "")

    def popen(self, cmd, *args, **kwargs):
        # The Buildx build runs through Popen: it prints nothing and exits 0
        self.calls.append(list(cmd))
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )

    def buildx_build_command(self):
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


def plain_dockerfile(directory):
    dockerfile = directory / "Dockerfile"
    dockerfile.write_text("FROM ubuntu:22.04\nARG SOURCE_REPOSITORY\n")
    return dockerfile


def buildkit_dockerfile(directory):
    dockerfile = directory / "Dockerfile"
    dockerfile.write_text(
        "FROM ubuntu:22.04\nRUN --mount=type=cache,target=/var/cache/apt true\n"
    )
    return dockerfile


def build_config(**extra):
    return {
        "build_mode": "",
        "runtime_mode": "minimal",
        "z3_source": "local",
        "commit": "abc123",
        "dependencies": {},
        **extra,
    }


def expected_tag(builder, source_repository=None):
    # Without a repository the call is the one every caller made before.
    repository = {"source_repository": source_repository} if source_repository else {}
    return builder.generate_image_tag(
        impl_name="picoquic",
        version="rfc9000",
        tag_version="latest",
        target_platform=builder.get_effective_build_platform(),
        z3_source="local",
        **repository,
    )


def regular_build(builder, tmp_path, config):
    tag = builder.build_image(
        impl_name="picoquic",
        version="rfc9000",
        dockerfile_path=plain_dockerfile(tmp_path),
        context_path=tmp_path,
        config=config,
    )
    return tag, builder.client.images.build.call_args.kwargs


def buildx_build(builder, cli, tmp_path, config):
    builder.client.images.get.side_effect = None
    builder.client.images.get.return_value = MagicMock(id="sha256:fork")
    tag = builder.build_image(
        impl_name="picoquic",
        version="rfc9000",
        dockerfile_path=buildkit_dockerfile(tmp_path),
        context_path=tmp_path,
        config=config,
    )
    builder.client.images.build.assert_not_called()
    return tag, cli.buildx_build_command()


def tag_in(command):
    return command[command.index("--tag") + 1]


def build_arguments(command):
    return [command[i + 1] for i, arg in enumerate(command) if arg == "--build-arg"]


def build_on(path, make_builder, tmp_path, config):
    """Build on one path; return the builder, the tag and the build arguments."""
    if path == "regular":
        builder, _ = make_builder(buildx_available=False)
        tag, call = regular_build(builder, tmp_path, config)
        assert call["tag"] == tag
        return builder, tag, call["buildargs"]
    builder, cli = make_builder(buildx_available=True)
    tag, command = buildx_build(builder, cli, tmp_path, config)
    assert tag_in(command) == tag
    arguments = dict(a.split("=", 1) for a in build_arguments(command))
    return builder, tag, arguments


def with_user_build_args(**build_args):
    """The per-service Docker config the mixin hands to build_image."""
    return {"resolved_docker": {"build_args": build_args}}


# Docker's reference grammar: lowercase name components joined by '.', '_',
# '__' or a run of '-', then an optional tag part of at most 128 characters.
NAME_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
DOCKER_REFERENCE = re.compile(
    rf"{NAME_COMPONENT}(?:/{NAME_COMPONENT})*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}})?"
)


def is_docker_reference(tag):
    return DOCKER_REFERENCE.fullmatch(tag) is not None


# --- the regular build path ---------------------------------------------------


def test_regular_build_without_repository_keeps_tag_and_build_arguments(
    make_builder, tmp_path
):
    builder, _ = make_builder(buildx_available=False)

    tag, call = regular_build(builder, tmp_path, build_config())

    assert tag == expected_tag(builder)
    assert "-src" not in tag
    assert call["tag"] == tag
    assert "SOURCE_REPOSITORY" not in call["buildargs"]


def test_regular_build_of_a_fork_passes_its_repository_and_tags_it(
    make_builder, tmp_path
):
    builder, _ = make_builder(buildx_available=False)

    tag, call = regular_build(builder, tmp_path, build_config(source_repository=FORK))

    assert tag == expected_tag(builder, FORK)
    assert tag.endswith(FORK_SUFFIX)
    assert call["tag"] == tag
    assert call["buildargs"]["SOURCE_REPOSITORY"] == FORK


# --- the buildx build path ----------------------------------------------------


def test_buildx_build_without_repository_keeps_tag_and_build_arguments(
    make_builder, tmp_path
):
    builder, cli = make_builder(buildx_available=True)

    tag, command = buildx_build(builder, cli, tmp_path, build_config())

    assert tag == expected_tag(builder)
    assert tag_in(command) == tag
    assert not [a for a in build_arguments(command) if a.startswith("SOURCE_")]


def test_buildx_build_of_a_fork_passes_its_repository_and_tags_it(
    make_builder, tmp_path
):
    builder, cli = make_builder(buildx_available=True)

    tag, command = buildx_build(
        builder, cli, tmp_path, build_config(source_repository=FORK)
    )

    assert tag == expected_tag(builder, FORK)
    assert tag.endswith(FORK_SUFFIX)
    assert tag_in(command) == tag
    assert f"SOURCE_REPOSITORY={FORK}" in build_arguments(command)


def test_the_base_image_build_argument_never_carries_the_repository(
    make_builder, tmp_path
):
    builder, cli = make_builder(buildx_available=True)

    _, command = buildx_build(
        builder, cli, tmp_path, build_config(source_repository=FORK)
    )

    base_images = [a for a in build_arguments(command) if a.startswith("BASE_IMAGE=")]
    assert len(base_images) == 1
    assert "-src" not in base_images[0]


# --- a SOURCE_REPOSITORY in the user build arguments --------------------------

BOTH_PATHS = pytest.mark.parametrize("path", ["regular", "buildx"])
BLANKS = pytest.mark.parametrize("blank", ["", "   ", "\t\n"])


@BOTH_PATHS
def test_a_fork_named_in_the_build_arguments_gets_its_own_tag(
    path, make_builder, tmp_path
):
    config = build_config(**with_user_build_args(SOURCE_REPOSITORY=FORK))

    builder, tag, arguments = build_on(path, make_builder, tmp_path, config)

    assert tag == expected_tag(builder, FORK)
    assert tag.endswith(FORK_SUFFIX)
    assert arguments["SOURCE_REPOSITORY"] == FORK


@BOTH_PATHS
def test_the_source_repository_field_wins_over_the_build_argument(
    path, make_builder, tmp_path
):
    config = build_config(
        source_repository=FORK,
        **with_user_build_args(SOURCE_REPOSITORY=OTHER_FORK),
    )

    _, tag, arguments = build_on(path, make_builder, tmp_path, config)

    assert tag.endswith(FORK_SUFFIX)
    assert arguments["SOURCE_REPOSITORY"] == FORK


@BOTH_PATHS
@BLANKS
def test_a_blank_repository_counts_as_unset(path, blank, make_builder, tmp_path):
    config = build_config(
        source_repository=blank, **with_user_build_args(SOURCE_REPOSITORY=blank)
    )

    builder, tag, arguments = build_on(path, make_builder, tmp_path, config)

    assert tag == expected_tag(builder)
    assert "-src" not in tag
    assert "SOURCE_REPOSITORY" not in arguments


@BOTH_PATHS
def test_a_blank_field_lets_the_build_argument_count(path, make_builder, tmp_path):
    config = build_config(
        source_repository="   ", **with_user_build_args(SOURCE_REPOSITORY=FORK)
    )

    _, tag, arguments = build_on(path, make_builder, tmp_path, config)

    assert tag.endswith(FORK_SUFFIX)
    assert arguments["SOURCE_REPOSITORY"] == FORK


@BOTH_PATHS
@pytest.mark.parametrize(
    "named_in",
    [
        {"source_repository": f"  {FORK}\n"},
        with_user_build_args(SOURCE_REPOSITORY=f"\t{FORK} "),
    ],
    ids=["field", "build-args"],
)
def test_a_padded_repository_reaches_docker_stripped(
    path, named_in, make_builder, tmp_path
):
    """The build argument and the tag's hash both see the URL without padding."""
    builder, tag, arguments = build_on(
        path, make_builder, tmp_path, build_config(**named_in)
    )

    assert arguments["SOURCE_REPOSITORY"] == FORK
    assert tag == expected_tag(builder, FORK)
    assert tag.endswith(FORK_SUFFIX)


# --- the image cache and registry ---------------------------------------------


def test_the_builds_write_only_under_the_temporary_home(make_builder, tmp_path, home):
    builder, _ = make_builder(buildx_available=False)
    # A built image is listed only under a config that forces no builds
    builder.global_config = GlobalConfig(
        docker=DockerConfig(force_build_docker_image=False, use_buildx=False)
    )

    regular_build(builder, tmp_path, build_config(source_repository=FORK))

    panther_dir = home / ".panther"
    assert builder.docker_registry.registry_path.parent == panther_dir
    assert builder.image_cache.cache_file.parent == panther_dir
    assert (panther_dir / "docker_registry.json").is_file()


@pytest.mark.parametrize(
    "fixture", ["real_docker_builder", "real_docker_builder_with_config"]
)
def test_the_docker_builder_fixtures_write_under_a_temporary_home(fixture, request):
    """The shared builder fixtures build under the autouse temporary HOME.

    So their image cache and registry stay out of the developer's ~/.panther.
    """
    builder = request.getfixturevalue(fixture)

    for path in (
        builder.image_cache.cache_file,
        builder.docker_registry.registry_path,
    ):
        assert path.parent == Path.home() / ".panther"
        assert not path.is_relative_to(DEVELOPER_HOME / ".panther")


# --- the tag's repository hash ------------------------------------------------


def test_the_repository_hash_is_short_deterministic_and_per_url(make_builder):
    builder, _ = make_builder(buildx_available=False)

    first = expected_tag(builder, FORK)
    again = expected_tag(builder, FORK)
    other = expected_tag(builder, OTHER_FORK)

    assert first == again
    assert first != other
    assert first == expected_tag(builder) + FORK_SUFFIX
    assert other.endswith(
        "-src" + hashlib.sha256(OTHER_FORK.encode("utf-8")).hexdigest()[:8]
    )


def test_the_repository_hash_survives_the_length_cut(make_builder):
    builder, _ = make_builder(buildx_available=False)

    tag = builder.generate_image_tag(
        impl_name="an_implementation_name_long_enough_to_be_cut_" * 3,
        version="rfc9000",
        tag_version="latest",
        build_mode="release-static-pgo",
        runtime_mode="profile",
        target_platform="linux/amd64",
        z3_source="pip",
        source_repository=FORK,
    )

    assert len(tag) <= MAX_TAG_LENGTH
    assert tag.endswith(
        ":latest-release-static-pgo-profile-z3pip-linux-amd64" + FORK_SUFFIX
    )
    assert is_docker_reference(tag)


def test_a_long_tag_part_is_kept_whole_past_the_length_limit():
    """From MAX_TAG_LENGTH characters after ':', the cut drops only a few."""
    name = "n" * 120

    assert sanitize_docker_tag(f"{name}:{'t' * 99}") == ":" + "t" * 99
    for tag_length in (MAX_TAG_LENGTH, MAX_TAG_LENGTH + 5):
        tag_part = "t" * tag_length
        result = sanitize_docker_tag(f"{name}:{tag_part}")
        dropped = tag_length - MAX_TAG_LENGTH + 1
        assert result == f"{name[:-dropped]}:{tag_part}"
        assert len(result) > MAX_TAG_LENGTH


# --- the service manager ------------------------------------------------------


class PicoquicLikeService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager, and an event log."""

    def __init__(self, service_config):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = "picoquic_server"
        self.global_config = None
        self.service_config_to_test = service_config
        self.events = []

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        self.events.append(event)


def service_config(**fields):
    return ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "role": "server"},
        **fields,
    )


@pytest.fixture
def service_builder(make_builder):
    """The real builder behind the service manager; the base image is not built."""
    real, _ = make_builder(buildx_available=False)
    # No image exists locally, so the service image is built.
    real.client.images.get.side_effect = docker.errors.ImageNotFound("absent")
    builder = MagicMock(wraps=real)

    def build_image(impl_name, **kwargs):
        if impl_name == BASE_IMAGE:
            return f"{BASE_IMAGE}:latest"
        return real.build_image(impl_name=impl_name, **kwargs)

    builder.build_image.side_effect = build_image
    docker_class = MagicMock(name="DockerBuilder")
    docker_class.get_instance.return_value = builder
    docker_class.return_value = builder
    docker_class.was_built_this_session.return_value = False
    with patch(MIXIN_BUILDER, docker_class), patch(LAZY_BUILDER, docker_class):
        yield real, builder


@pytest.fixture
def plugin_manager(tmp_path):
    plugin_file = tmp_path / "picoquic.py"
    plugin_file.write_text("")
    plain_dockerfile(tmp_path)
    info = SimpleNamespace(path=str(plugin_file))
    return SimpleNamespace(get_plugin=lambda name: info, experiment_context=None)


def service_build_config(builder):
    configs = [
        c.kwargs["config"]
        for c in builder.build_image.call_args_list
        if c.kwargs["impl_name"] == "picoquic"
    ]
    assert len(configs) == 1
    return configs[0]


def test_a_service_expects_the_tag_the_builder_builds_for_its_fork(
    service_builder, plugin_manager
):
    real, builder = service_builder
    # The expected tag uses the target platform, the build the effective one.
    assert real.get_target_platform() == real.get_effective_build_platform()
    service = PicoquicLikeService(service_config(source_repository=FORK))

    service.prepare(plugin_manager)

    built = real.client.images.build.call_args.kwargs
    assert service.docker_image_tag == built["tag"]
    assert built["tag"].endswith(FORK_SUFFIX)
    assert built["buildargs"]["SOURCE_REPOSITORY"] == FORK
    assert service_build_config(builder)["source_repository"] == FORK


def test_a_service_without_repository_builds_the_tag_it_always_had(
    service_builder, plugin_manager
):
    real, builder = service_builder
    service = PicoquicLikeService(service_config())

    service.prepare(plugin_manager)

    built = real.client.images.build.call_args.kwargs
    assert service.docker_image_tag == built["tag"]
    assert "-src" not in built["tag"]
    assert "SOURCE_REPOSITORY" not in built["buildargs"]
    assert "source_repository" not in service_build_config(builder)


def test_a_service_expects_the_tag_of_a_fork_named_in_its_build_arguments(
    service_builder, plugin_manager
):
    real, builder = service_builder
    service = PicoquicLikeService(
        service_config(docker={"build_args": {"SOURCE_REPOSITORY": FORK}})
    )
    # The global Docker config is what makes the service's build_args reach
    # the builder; the regular build path is the one checked here.
    service.global_config = SimpleNamespace(docker=DockerConfig(use_buildx=False))

    service.prepare(plugin_manager)

    built = real.client.images.build.call_args.kwargs
    assert service.docker_image_tag == built["tag"]
    assert built["tag"].endswith(FORK_SUFFIX)
    assert built["buildargs"]["SOURCE_REPOSITORY"] == FORK
    assert service_build_config(builder)["source_repository"] == FORK


def test_a_service_expects_the_tag_of_a_fork_named_in_the_global_build_arguments(
    service_builder, plugin_manager
):
    real, builder = service_builder
    service = PicoquicLikeService(service_config())
    service.global_config = SimpleNamespace(
        docker=DockerConfig(use_buildx=False, build_args={"SOURCE_REPOSITORY": FORK})
    )

    service.prepare(plugin_manager)

    built = real.client.images.build.call_args.kwargs
    assert service.docker_image_tag == built["tag"]
    assert built["tag"].endswith(FORK_SUFFIX)
    assert built["buildargs"]["SOURCE_REPOSITORY"] == FORK
    assert service_build_config(builder)["source_repository"] == FORK


def test_a_service_build_argument_wins_over_the_global_one(
    service_builder, plugin_manager
):
    real, builder = service_builder
    service = PicoquicLikeService(
        service_config(docker={"build_args": {"SOURCE_REPOSITORY": FORK}})
    )
    service.global_config = SimpleNamespace(
        docker=DockerConfig(
            use_buildx=False, build_args={"SOURCE_REPOSITORY": OTHER_FORK}
        )
    )

    service.prepare(plugin_manager)

    built = real.client.images.build.call_args.kwargs
    assert service.docker_image_tag == built["tag"]
    assert built["tag"].endswith(FORK_SUFFIX)
    assert built["buildargs"]["SOURCE_REPOSITORY"] == FORK
    assert service_build_config(builder)["source_repository"] == FORK


def warnings_of_no_effect(service, plugin_manager):
    """Prepare the service and return the WARNINGs that a repository is unused."""
    lines = []

    def keep(logger, level, message, args, **kwargs):
        if level == logging.WARNING and "source_repository" in str(message):
            lines.append(str(message) % args)

    with patch.object(logging.Logger, "_log", keep):
        service.prepare(plugin_manager)
    return lines


@pytest.mark.parametrize("image_exists", [False, True], ids=["built", "found"])
def test_a_repository_the_build_file_does_not_take_gets_a_warning(
    service_builder, plugin_manager, tmp_path, image_exists
):
    """In each run, also one that finds the image that an earlier run built."""
    real, _ = service_builder
    (tmp_path / "Dockerfile").write_text("FROM ubuntu:22.04\n")
    if image_exists:
        real.client.images.get.side_effect = None

    named = PicoquicLikeService(service_config(source_repository=FORK))
    unnamed = PicoquicLikeService(service_config())

    assert warnings_of_no_effect(unnamed, plugin_manager) == []
    assert warnings_of_no_effect(named, plugin_manager) == [
        "source_repository has no effect on picoquic: its Dockerfile clones no "
        "such repository, so the program is the usual one"
    ]


def test_a_repository_the_build_file_takes_gets_no_warning(
    service_builder, plugin_manager
):
    service = PicoquicLikeService(service_config(source_repository=FORK))

    assert warnings_of_no_effect(service, plugin_manager) == []


def test_the_fields_description_names_each_program_that_takes_no_repository():
    """Read from the build files shipped for the tested programs.

    The Ivy tester's are in a submodule that may be absent, so they are not read.
    """
    without = {
        build_file.parent.name
        for build_file in QUIC_IUTS.parent.rglob("Dockerfile*")
        if "SOURCE_REPOSITORY" not in declared_build_args(build_file.read_text())
    }

    assert without == {"frr_bgp", "ping_pong", "quant"}
    description = ServiceConfig.model_fields["source_repository"].description
    assert "for frr_bgp, ping_pong, quant and the Ivy tester" in description


@pytest.mark.parametrize(
    "unusable",
    ["   ", 42, MagicMock(name="source_repository")],
    ids=["blank", "int", "mock"],
)
def test_a_service_with_an_unusable_repository_builds_the_plain_tag(
    service_builder, plugin_manager, unusable
):
    real, builder = service_builder
    # model_copy skips validation, as a value set after load would.
    config = service_config().model_copy(update={"source_repository": unusable})
    service = PicoquicLikeService(config)

    service.prepare(plugin_manager)

    built = real.client.images.build.call_args.kwargs
    assert service.docker_image_tag == built["tag"]
    assert "-src" not in built["tag"]
    assert "SOURCE_REPOSITORY" not in built["buildargs"]
    assert "source_repository" not in service_build_config(builder)


# --- the cloning Dockerfiles --------------------------------------------------

QUIC_IUTS = Path(__file__).resolve().parents[3] / "panther/plugins/services/iut/quic"

# Each Dockerfile that clones its IUT, the URL it cloned before SOURCE_REPOSITORY
# (its default), and the directory the clone is checked out into.
CLONING_DOCKERFILES = [
    (
        "picoquic/Dockerfile",
        "https://github.com/private-octopus/picoquic.git",
        "picoquic",
    ),
    (
        "picoquic/Dockerfile.buildkit",
        "https://github.com/private-octopus/picoquic.git",
        "picoquic",
    ),
    (
        "picoquic_shadow/Dockerfile",
        "https://github.com/ElNiak/picoquic.git",
        "picoquic",
    ),
    (
        "picoquic_shadow/Dockerfile.buildkit",
        "https://github.com/private-octopus/picoquic.git",
        "picoquic",
    ),
    ("quiche/Dockerfile", "https://github.com/cloudflare/quiche", "quiche"),
    ("quiche/Dockerfile.buildkit", "https://github.com/cloudflare/quiche", "quiche"),
    ("aioquic/Dockerfile", "https://github.com/aiortc/aioquic.git", "aioquic"),
    ("aioquic/Dockerfile.buildkit", "https://github.com/aiortc/aioquic.git", "aioquic"),
    ("quinn/Dockerfile", "https://github.com/quinn-rs/quinn.git", "quinn"),
    ("quinn/Dockerfile.buildkit", "https://github.com/quinn-rs/quinn.git", "quinn"),
    ("lsquic/Dockerfile", "https://github.com/litespeedtech/lsquic.git", "lsquic"),
    (
        "lsquic/Dockerfile.buildkit",
        "https://github.com/litespeedtech/lsquic.git",
        "lsquic",
    ),
    ("quic_go/Dockerfile", "https://github.com/lucas-clemente/quic-go", "quic-go"),
    (
        "quic_go/Dockerfile.buildkit",
        "https://github.com/lucas-clemente/quic-go",
        "quic-go",
    ),
]
BORINGSSL = "https://boringssl.googlesource.com/boringssl"


def dockerfile_stages(relative_path):
    """Split a Dockerfile into stages of logical instructions.

    Comment lines go, as Docker drops them even inside a continued
    instruction, and continued lines are joined. A new stage starts at each
    FROM; instructions before the first FROM form stage 0.
    """
    stages = [[]]
    for instruction in dockerfile_instructions(QUIC_IUTS / relative_path):
        if instruction.split()[0].upper() == "FROM":
            stages.append([])
        stages[-1].append(instruction)
    return stages


def runs_in(relative_path):
    return [
        text
        for stage in dockerfile_stages(relative_path)
        for text in stage
        if text.startswith("RUN")
    ]


def arg_default(instruction):
    match = re.fullmatch(r"ARG\s+SOURCE_REPOSITORY=(\S+)", instruction)
    return match.group(1) if match else None


def file_default(relative_path):
    """Return the default of the file's first ``ARG SOURCE_REPOSITORY``, if any."""
    stages = dockerfile_stages(relative_path)
    defaults = [arg_default(text) for stage in stages for text in stage]
    return next((default for default in defaults if default), None)


# --- reading a RUN instruction's shell script ---------------------------------

OPERATORS = (";;", "&&", "||", ";", "|", "&", "(", ")")
# Words that end a command list when they start a command.
LIST_ENDS = {")", "}", ";;", "then", "elif", "else", "fi", "do", "done", "esac"}
REPOSITORY_VARIABLES = {"${SOURCE_REPOSITORY}", "$SOURCE_REPOSITORY"}
NEVER_FAILS = {"echo", "printf", "true", "false", "exit"}


def split_operators(token):
    """Split a run of operator characters, such as ``);``, into operators."""
    operators = []
    while token:
        operator = next(op for op in OPERATORS if token.startswith(op))
        operators.append(operator)
        token = token[len(operator) :]
    return operators


def script_text(run):
    """Return a RUN instruction's script: its text without RUN and ``--`` flags."""
    script = run.split(None, 1)[1]
    while script.startswith("--"):
        script = script.split(None, 1)[1]
    return script


def shell_words(run):
    """Split a RUN instruction's script into words and operators.

    The RUN keyword and its ``--`` flags go. shlex reads the quotes and drops
    a ``#`` comment to the end of the joined line, as the shell does for a
    ``#`` that starts a word (shlex also starts one inside a word, which the
    shell does not; no RUN in these files has such a ``#``); ``;``, ``&``,
    ``|``, ``(`` and ``)`` become operators, and a ``$(...)`` stays in its
    word.
    """
    lexer = shlex.shlex(script_text(run), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    tokens = []
    for token in lexer:
        if all(char in ";&|()" for char in token):
            tokens.extend(split_operators(token))
        else:
            tokens.append(token)
    words = []
    while tokens:
        token = tokens.pop(0)
        if token.endswith("$") and tokens and tokens[0] == "(":
            depth, parts = 0, [token]
            while True:
                part = tokens.pop(0)
                depth += {"(": 1, ")": -1}.get(part, 0)
                parts.append(part)
                if depth == 0:
                    break
            token = parts[0] + " ".join(parts[1:])
        words.append(token)
    return words


def is_repository_test(words):
    """Return whether a command is ``[ "${SOURCE_REPOSITORY}" = URL ]``."""
    return (
        len(words) == 5
        and words[0] == "["
        and words[1] in REPOSITORY_VARIABLES
        and words[2] == "="
        and words[4] == "]"
    )


class Exit(Exception):
    """An ``exit`` ends the script, or the subshell it runs in."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status


class Script:
    """A RUN instruction's sh script: its commands, and how it ends.

    It reads lists, ``&&`` and ``||``, pipelines, subshells, braces, ``if``,
    ``while`` and ``case``. ``status`` runs it with every command succeeding
    except ``failing``, ``false`` and ``exit``; ``[ "${SOURCE_REPOSITORY}" =
    URL ]`` holds only when the build uses the file's default repository and
    URL is that default. Any other ``if`` test may go either way, so the
    branch that holds ``failing`` runs unless its own test fails on a
    repository test (an ``else`` branch runs without its earlier tests).
    A ``while`` body runs once; of a ``case``, only the arm that holds
    ``failing`` runs. It approximates sh and claims no exact boundary of
    where it differs: it reads ``&`` as ``;`` and ``!`` as a command name,
    runs a pipeline's elements in the script itself rather than in subshells,
    counts no command in an ``if`` or ``while`` test, and splits words with
    ``shlex``, which does not group backquotes. So its verdict on a mask
    written near a backgrounding ``&``, a ``!``, an ``exit`` in a pipeline, a
    condition, a group, or quoting and substitution can differ from sh's,
    either way.
    """

    def __init__(self, run, default_url):
        self.default_url = default_url
        self.tokens = shell_words(run)
        self.position = 0
        self.commands = []
        self.tree = self.parse_list(condition=False)
        assert self.position == len(self.tokens), self.tokens[self.position :]

    def peek(self):
        if self.position < len(self.tokens):
            return self.tokens[self.position]
        return None

    def take(self, expected=None):
        token = self.peek()
        assert expected in (None, token), (expected, token, self.tokens)
        self.position += 1
        return token

    def parse_list(self, condition):
        items = []
        while self.peek() is not None and self.peek() not in LIST_ENDS:
            items.append(self.parse_and_or(condition))
            if self.peek() in (";", "&"):
                self.take()
        return ("list", items)

    def parse_and_or(self, condition):
        first = self.parse_pipeline(condition)
        rest = []
        while self.peek() in ("&&", "||"):
            rest.append((self.take(), self.parse_pipeline(condition)))
        return ("and_or", first, rest)

    def parse_pipeline(self, condition):
        commands = [self.parse_command(condition)]
        while self.peek() == "|":
            self.take()
            commands.append(self.parse_command(condition))
        return ("pipeline", commands)

    def parse_command(self, condition):
        token = self.peek()
        if token in ("(", "{"):
            self.take()
            body = self.parse_list(condition)
            self.take(")" if token == "(" else "}")
            return ("subshell", body) if token == "(" else body
        if token == "if":
            return self.parse_if(condition)
        if token == "while":
            self.take()
            test = self.parse_list(condition=True)
            self.take("do")
            body = self.parse_list(condition)
            self.take("done")
            return ("while", test, body)
        if token == "case":
            self.take()
            self.take()
            self.take("in")
            arms = []
            while self.peek() != "esac":
                while self.take() != ")":
                    pass
                first = len(self.commands)
                body = self.parse_list(condition)
                arms.append((range(first, len(self.commands)), body))
                if self.peek() == ";;":
                    self.take()
            self.take("esac")
            return ("case", arms)
        words = []
        while self.peek() is not None and self.peek() not in OPERATORS:
            words.append(self.take())
        assert words, (token, self.tokens)
        self.commands.append(SimpleNamespace(words=words, condition=condition))
        return ("command", len(self.commands) - 1)

    def parse_if(self, condition):
        branches = []
        while self.take() in ("if", "elif"):
            test = self.parse_list(condition=True)
            self.take("then")
            branches.append((test, *self.parse_body(condition)))
            if self.peek() == "else":
                self.take()
                branches.append((None, *self.parse_body(condition)))
            if self.peek() == "fi":
                break
        self.take("fi")
        return ("if", branches)

    def parse_body(self, condition):
        """Return a command list and the range of the commands it holds."""
        first = len(self.commands)
        body = self.parse_list(condition)
        return body, range(first, len(self.commands))

    def status(self, default, failing=None):
        """Run the script; return its exit status and the commands that ran."""
        ran = set()

        def command(index):
            words = self.commands[index].words
            ran.add(index)
            if index == failing or words[0] == "false":
                return 1
            if words[0] == "exit":
                raise Exit(int(words[1]) if len(words) > 1 else 0)
            if is_repository_test(words):
                return 0 if default and words[3] == self.default_url else 1
            return 0

        def run(node):
            kind = node[0]
            if kind == "command":
                return command(node[1])
            if kind == "list":
                result = 0
                for item in node[1]:
                    result = run(item)
                return result
            if kind == "and_or":
                result = run(node[1])
                for operator, item in node[2]:
                    if (operator == "&&") == (result == 0):
                        result = run(item)
                return result
            if kind == "pipeline":
                return [run(item) for item in node[1]][-1]
            if kind == "subshell":
                try:
                    return run(node[1])
                except Exit as exit_:
                    return exit_.status
            if kind == "if":
                # A test other than a repository test may go either way: the
                # branch that holds the failing command is tried first.
                held = [b for b in node[1] if failing in b[2]]
                for test, body, _ in held + node[1]:
                    if test is None or run(test) == 0:
                        return run(body)
                return 0
            if kind == "while":
                return run(node[2]) if run(node[1]) == 0 else 0
            arms = [body for span, body in node[1] if failing in span]
            return run(arms[0]) if arms else 0

        try:
            return run(self.tree), ran
        except Exit as exit_:
            return exit_.status, ran

    def soft_failures(self, default):
        """Return each command whose failure alone leaves the script at 0.

        A command in an ``if`` or ``while`` test, a repository test, an
        assignment, and ``echo``, ``printf``, ``true``, ``false`` and ``exit``
        are not counted.
        """
        soft = []
        for index, found in enumerate(self.commands):
            words = found.words
            if (
                found.condition
                or words[0] in NEVER_FAILS
                or is_repository_test(words)
                or all(re.match(r"[A-Za-z_]\w*=", word) for word in words)
            ):
                continue
            result, ran = self.status(default, failing=index)
            if index in ran and result == 0:
                soft.append(" ".join(words))
        return soft


def scripts_in(relative_path):
    default = file_default(relative_path)
    return [Script(run, default) for run in runs_in(relative_path)]


def iut_clones(relative_path):
    """Return each RUN's script and command that clones from SOURCE_REPOSITORY."""
    return [
        (script, found.words)
        for script in scripts_in(relative_path)
        for found in script.commands
        if found.words[:2] == ["git", "clone"]
        and REPOSITORY_VARIABLES & set(found.words)
    ]


@pytest.mark.parametrize(
    "relative_path, url, directory",
    CLONING_DOCKERFILES,
    ids=[path for path, _, _ in CLONING_DOCKERFILES],
)
def test_a_cloning_dockerfile_clones_its_iut_from_source_repository(
    relative_path, url, directory
):
    """The IUT is cloned once, unconditionally, from the ARG declared before.

    Parsed, the clone command is ``git clone -- "${SOURCE_REPOSITORY}"
    <directory>`` (the variable quoted or not, braced or not), and it runs
    whichever repository the build uses. The stage
    that holds it declares the ARG, with the URL it cloned before, first; no
    other stage declares it. That URL is never cloned directly, and every
    repository test in the file compares with it.
    """
    stages = dockerfile_stages(relative_path)

    clones = iut_clones(relative_path)
    assert len(clones) == 1, clones
    words = clones[0][1]
    assert words[:3] == ["git", "clone", "--"], words
    assert words[3] in REPOSITORY_VARIABLES and words[4:] == [directory], words
    script = clones[0][0]
    clone_index = next(
        index
        for index, found in enumerate(script.commands)
        if found.words == clones[0][1]
    )
    for default in (True, False):
        assert clone_index in script.status(default)[1]

    cloning_stages = 0
    for index, stage in enumerate(stages):
        clone_runs = [
            i
            for i, text in enumerate(stage)
            if text.startswith("RUN")
            and any(
                found.words[:2] == ["git", "clone"]
                and REPOSITORY_VARIABLES & set(found.words)
                for found in Script(text, url).commands
            )
        ]
        if not clone_runs:
            assert not any(arg_default(text) for text in stage), (index, stage)
            continue
        cloning_stages += 1
        assert index > 0, "the IUT clone sits before any FROM"
        declared = [i for i, text in enumerate(stage) if arg_default(text)]
        assert [arg_default(stage[i]) for i in declared] == [url]
        assert declared[0] < clone_runs[0]
    assert cloning_stages == 1

    commands = [found.words for s in scripts_in(relative_path) for found in s.commands]
    assert not [
        words for words in commands if words[:2] == ["git", "clone"] and url in words
    ]
    tests = [words for words in commands if is_repository_test(words)]
    assert {words[3] for words in tests} <= {url}


# Each file whose IUT clone RUN also checks out a pin, and whether a failed
# checkout from the default repository leaves that RUN at 0 (True) or fails
# it (False).
CHECKOUT_IGNORED_FOR_DEFAULT = {
    "picoquic/Dockerfile": False,
    "picoquic/Dockerfile.buildkit": True,
    "picoquic_shadow/Dockerfile": False,
    "picoquic_shadow/Dockerfile.buildkit": True,
    "aioquic/Dockerfile": False,
    "aioquic/Dockerfile.buildkit": False,
    "quinn/Dockerfile": False,
    "quinn/Dockerfile.buildkit": False,
    "lsquic/Dockerfile": False,
    "lsquic/Dockerfile.buildkit": True,
    "quic_go/Dockerfile": True,
    "quic_go/Dockerfile.buildkit": False,
}


@pytest.mark.parametrize("relative_path", sorted(CHECKOUT_IGNORED_FOR_DEFAULT))
def test_a_fork_whose_checkout_fails_fails_the_build(relative_path):
    """From another repository, a failed checkout fails the clone's RUN.

    With the default repository, a failed checkout leaves that RUN at 0 in
    the files whose CHECKOUT_IGNORED_FOR_DEFAULT row is True, and fails it in
    those whose row is False.
    """
    script = iut_clones(relative_path)[0][0]
    checkouts = {
        " ".join(found.words)
        for found in script.commands
        if found.words[:2] == ["git", "checkout"]
    }
    assert checkouts

    other = script.soft_failures(default=False)
    default = script.soft_failures(default=True)

    assert not checkouts & set(other)
    ignored = bool(checkouts & set(default))
    assert ignored == CHECKOUT_IGNORED_FOR_DEFAULT[relative_path]


# The buildkit file whose IUT cmake cache mount, not keyed by the repository,
# holds the object files of the build that saved it, and that cache. The
# picoquic and picoquic_shadow buildkit files cache no compiled code.
IUT_CMAKE_CACHES = {
    "lsquic/Dockerfile.buildkit": "/tmp/lsquic-build/cmake_cache",
}


@pytest.mark.parametrize("relative_path", sorted(IUT_CMAKE_CACHES))
def test_only_a_default_build_restores_and_saves_the_cmake_cache(relative_path):
    """A build from another repository neither restores nor saves the cache."""
    cache = IUT_CMAKE_CACHES[relative_path]
    copies = {}
    for default in (True, False):
        copies[default] = [
            " ".join(script.commands[index].words)
            for script in scripts_in(relative_path)
            for index in sorted(script.status(default)[1])
            if script.commands[index].words[0] == "cp"
            and any(word.startswith(cache) for word in script.commands[index].words)
        ]

    assert copies[True] == [
        f"cp -r {cache}/* . 2>/dev/null",
        f"cp -r CMakeCache.txt CMakeFiles/ Makefile {cache}/ 2>/dev/null",
    ]
    assert copies[False] == []


def test_lsquic_keeps_cloning_boringssl_from_its_own_url():
    for relative_path in ("lsquic/Dockerfile", "lsquic/Dockerfile.buildkit"):
        commands = [
            found.words
            for script in scripts_in(relative_path)
            for found in script.commands
        ]
        assert ["git", "clone", BORINGSSL] in commands


# Each file's RUNs that hold a command whose failure alone leaves the RUN at 0,
# by the RUN's index among the file's RUN instructions, with each such command
# and the repository it does so for: a test run; a cache copy; the first
# command of a pipeline (jq feeding a dependency loop, curl feeding rustup's
# installer), whose status sh ignores; quic_go's clone RUN, whose steps are
# joined by ';', and its `cd /opt/quic-go/;` steps, kept as they are; and,
# from the default repository only, the IUT's checkout in lsquic's buildkit
# file and in quic_go's file, and the IUT's checkout of VERSION in the
# picoquic and picoquic_shadow buildkit files. Keyed per RUN, the same command
# text in two RUNs (the dependency loop's `make` and the IUT build's own) is
# checked in each, so in the picoquic and picoquic_shadow buildkit files a new
# mask on the IUT's clone, checkout, cmake or make fails this test, and in
# aioquic's files a new mask on its clone, checkout, pip install or interpreter
# link does.
ANY = "any repository"
DEFAULT = "default repository"
# The dependency loop of the picoquic and picoquic_shadow buildkit files,
# which builds picotls in an `echo $DEPENDENCIES | jq -c '.[]' | while
# read ...` loop whose failures do not fail the RUN, as accepted: every loop
# command whose failure alone leaves the RUN at 0 is listed. The loop's final
# `cd /opt` is not, as the while's status is its last command's, and the
# three DEP_x=$(... jq ...) assignments are skipped by the evaluator, so a
# failed jq inside them is not checked. The copy from /tmp/git-cache and
# `git fetch` come from the "Using cached repository" arm, listed because the
# evaluator tries both arms of the if. picotls's cmake carries the expansion
# that passes gdb's compile flags, as the shell words the evaluator reads.
DEPENDENCY_LOOP = {
    "OPENSSL_INCLUDE_DIR=/usr/include/openssl cmake . "
    "${DEBUG_CFLAGS:+-DCMAKE_BUILD_TYPE=Debug "
    "-DCMAKE_C_FLAGS_DEBUG=${DEBUG_CFLAGS} "
    "-DCMAKE_CXX_FLAGS_DEBUG=${DEBUG_CFLAGS}}": ANY,
    "cd $DEP_NAME": ANY,
    "cp -r /opt/$DEP_NAME /tmp/git-cache/$DEP_NAME": ANY,
    "cp -r /tmp/git-cache/$DEP_NAME $DEP_NAME": ANY,
    "git checkout $DEP_COMMIT": ANY,
    "git clone $DEP_URL $DEP_NAME": ANY,
    "git fetch": ANY,
    "git submodule update --init --recursive": ANY,
    "jq -c .[]": ANY,
    "make": ANY,
    "make check": ANY,
}
SOFT_FAILURES = {
    "lsquic/Dockerfile": {6: {"make test": ANY}},
    "lsquic/Dockerfile.buildkit": {
        3: {
            "cp -r /tmp/boringssl-build/cmake_cache/* . 2>/dev/null": ANY,
            "cp -r CMakeCache.txt CMakeFiles/ Makefile "
            "/tmp/boringssl-build/cmake_cache/ 2>/dev/null": ANY,
        },
        4: {"git checkout v4.0.9": DEFAULT},
        5: {
            "cp -r /tmp/lsquic-build/cmake_cache/* . 2>/dev/null": DEFAULT,
            "make test": ANY,
            "cp -r CMakeCache.txt CMakeFiles/ Makefile "
            "/tmp/lsquic-build/cmake_cache/ 2>/dev/null": DEFAULT,
        },
    },
    "quiche/Dockerfile": {
        1: {"curl https://sh.rustup.rs -sSf": ANY},
        4: {"cargo test": ANY},
    },
    "quiche/Dockerfile.buildkit": {
        1: {"curl https://sh.rustup.rs -sSf": ANY},
        5: {"cargo test": ANY},
    },
    "picoquic/Dockerfile": {3: {"jq -c .[]": ANY}, 5: {"./picoquic_ct": ANY}},
    "picoquic_shadow/Dockerfile": {3: {"jq -c .[]": ANY}, 4: {"./picoquic_ct": ANY}},
    "picoquic/Dockerfile.buildkit": {
        1: DEPENDENCY_LOOP,
        2: {
            "./picoquic_ct": ANY,
            "git checkout ${VERSION}": DEFAULT,
        },
    },
    "picoquic_shadow/Dockerfile.buildkit": {
        1: DEPENDENCY_LOOP,
        2: {
            "./picoquic_ct": ANY,
            "git checkout ${VERSION}": DEFAULT,
        },
    },
    "aioquic/Dockerfile": {},
    "aioquic/Dockerfile.buildkit": {},
    "quinn/Dockerfile": {
        1: {"curl https://sh.rustup.rs -sSf": ANY},
        3: {"cargo test": ANY},
    },
    "quinn/Dockerfile.buildkit": {
        1: {"curl https://sh.rustup.rs -sSf": ANY},
        4: {"cargo test": ANY},
    },
    "quic_go/Dockerfile": {
        4: {
            "cd /opt": ANY,
            "git clone -- ${SOURCE_REPOSITORY} quic-go": ANY,
            "cd quic-go": ANY,
            "git fetch": ANY,
            "git checkout v0.45.2": DEFAULT,
            "git submodule update --init --recursive": ANY,
        },
        5: {"cd /opt/quic-go/": ANY},
        6: {"cd /opt/quic-go/": ANY},
        7: {"cd /opt/quic-go/": ANY},
    },
    "quic_go/Dockerfile.buildkit": {},
}


@pytest.mark.parametrize("relative_path", sorted(SOFT_FAILURES))
def test_a_failed_build_step_fails_the_image(relative_path):
    """Only the listed commands may fail without failing their RUN.

    Each command is failed alone, with every other command succeeding, from
    the default repository and from another one; a command that leaves its
    RUN at 0 must be listed for that RUN and that repository. So a step
    joined by ``;``, or followed by ``|| true`` or ``|| echo`` (in
    parentheses or not), fails this test unless it is listed.
    """
    found = {}
    for index, script in enumerate(scripts_in(relative_path)):
        default = set(script.soft_failures(default=True))
        other = set(script.soft_failures(default=False))
        for command in default | other:
            if command in default and command in other:
                repository = ANY
            else:
                repository = DEFAULT if command in default else "other repository"
            found.setdefault(index, {})[command] = repository

    assert found == SOFT_FAILURES[relative_path]


# --- the Go that lsquic's BoringSSL build needs -------------------------------

LSQUIC_DOCKERFILES = ["lsquic/Dockerfile", "lsquic/Dockerfile.buildkit"]
# quic_go's build file, which installs Go for its own build.
QUIC_GO_BUILDKIT = "quic_go/Dockerfile.buildkit"
# An official Go release archive on go.dev: its major and minor version, and
# the architecture part of its name.
GO_ARCHIVE = re.compile(
    r"https://go\.dev/dl/go(\d+)\.(\d+)(?:\.\d+)?\.linux-(\S+?)\.tar\.gz"
)
# The sha256 go.dev's release list publishes for each archive the files fetch.
GO_RELEASES = {
    "go1.21.10.linux-amd64.tar.gz": (
        "e330e5d977bf4f3bdc157bc46cf41afa5b13d66c914e12fd6b694ccda65fcf92"
    ),
    "go1.21.10.linux-arm64.tar.gz": (
        "428e0b9ecab5762b7c2be000ad1be6f432dccfcd99bb8b8aeeb757d987bfda9d"
    ),
    "go1.21.10.linux-armv6l.tar.gz": (
        "15af2bcf7c916895f3e4bc16fb94d4ddfbe9ec6ba2b3e096679f4837dd6a72ae"
    ),
}
# A stand-in for the PATH the stage inherits from its base image
# (panther_base_service sets a pyenv PATH first).
BASE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def go_install(relative_path):
    """Return the stage of the RUN that fetches Go, its index there, its script."""
    for stage in dockerfile_stages(relative_path):
        for index, text in enumerate(stage):
            if text.startswith("RUN") and "https://go.dev/dl/" in text:
                return stage, index, Script(text, file_default(relative_path))
    raise AssertionError(f"no RUN in {relative_path} fetches Go from go.dev")


def subtrees(node):
    """Yield a node of a ``Script`` tree and every node below it, parents first."""
    yield node
    kind = node[0]
    if kind == "command":
        return
    if kind == "pipeline":
        children = node[1]
    elif kind == "and_or":
        children = [node[1]] + [item for _, item in node[2]]
    elif kind == "list":
        children = node[1]
    elif kind == "subshell":
        children = [node[1]]
    elif kind == "if":
        children = [part for test, body, _ in node[1] for part in (test, body)]
    elif kind == "while":
        children = [node[1], node[2]]
    else:
        children = [body for _, body in node[1]]
    for child in children:
        if child is not None:
            yield from subtrees(child)


def pipelines(node):
    """Yield each pipeline of a ``Script`` tree as its elements' command indexes.

    An element that is not a simple command (a subshell, a group) is None.
    """
    for found in subtrees(node):
        if found[0] == "pipeline":
            yield [item[1] if item[0] == "command" else None for item in found[1]]


def env_path(instruction, path):
    """Return the PATH an ENV instruction leaves, given the PATH before it."""
    words = shlex.split(instruction.split(None, 1)[1])
    if "=" in words[0]:
        pairs = [word.split("=", 1) for word in words]
    else:
        # The older ``ENV key value`` form sets one variable.
        pairs = [(words[0], " ".join(words[1:]))]
    for key, value in pairs:
        if key == "PATH":
            path = value.replace("${PATH}", path).replace("$PATH", path)
    return path


def check_unpacked_go(relative_path, user):
    """Check a file's Go RUN and the PATH up to the first RUN that uses Go.

    Among the commands the Go RUN runs, a curl fetches the archive, an echo
    piped into ``sha256sum -c -`` checks it and one tar unpacks it, in that
    order, no command between the check and the tar names the archive file,
    and each of the three failing alone fails the RUN. The RUN comes before
    any USER of its stage, and the stage's ENV instructions, replayed up to
    the first RUN of the stage whose text holds ``user``, which comes after
    the Go RUN, put the unpacked bin first and keep the base PATH. No
    instruction of the file names Ubuntu's golang-go package.

    Args:
        relative_path: The Dockerfile, relative to the QUIC IUTs' directory.
        user: Text of the first RUN that needs the unpacked go.
    """
    stage, go_index, script = go_install(relative_path)
    status, ran = script.status(default=True)
    commands = {index: script.commands[index].words for index in sorted(ran)}

    assert status == 0
    curls = [index for index, words in commands.items() if words[0] == "curl"]
    checks = [index for index, words in commands.items() if words[0] == "sha256sum"]
    tars = [index for index, words in commands.items() if words[0] == "tar"]
    assert len(curls) == len(checks) == len(tars) == 1, commands
    curl, check, tar = curls[0], checks[0], tars[0]
    assert curl < check < tar

    assert commands[curl][:3] == ["curl", "-fL", "-o"] and len(commands[curl]) == 5
    archive_file, url = commands[curl][3:]
    archive = GO_ARCHIVE.fullmatch(url)
    assert archive, url
    assert (int(archive[1]), int(archive[2])) >= (1, 19)
    assert archive[3] == "${GO_ARCH}"
    assert commands[check] == ["sha256sum", "-c", "-"]
    assert commands.get(check - 1) == ["echo", f"${{GO_SHA256}}  {archive_file}"]
    assert [check - 1, check] in list(pipelines(script.tree))
    assert commands[tar][:2] == ["tar", "-C"]
    assert commands[tar][3:] == ["-xzf", archive_file]
    go_root = commands[tar][2]
    assert not [
        script.commands[index].words
        for index in range(check + 1, tar)
        if any(archive_file in word for word in script.commands[index].words)
    ]
    for index in (curl, check, tar):
        assert script.status(default=True, failing=index)[0] != 0, commands[index]

    assert not [text for text in stage[:go_index] if text.split()[0].upper() == "USER"]
    users = [
        index
        for index, text in enumerate(stage)
        if text.startswith("RUN") and user in text
    ]
    assert users and go_index < users[0]
    path = BASE_PATH
    for text in stage[: users[0]]:
        if text.split()[0].upper() == "ENV":
            path = env_path(text, path)
    assert path.split(":")[0] == f"{go_root}/go/bin", path
    assert path.endswith(":" + BASE_PATH), path
    stages = dockerfile_stages(relative_path)
    assert not [text for s in stages for text in s if "golang-go" in text]


@pytest.mark.parametrize("relative_path", LSQUIC_DOCKERFILES)
def test_lsquic_unpacks_a_checked_go_that_boringssl_finds_on_its_path(
    relative_path,
):
    """The Go archive is fetched, checked and unpacked, and its bin leads PATH.

    BoringSSL's CMake stops with "Could not find Go" when no go is on the
    PATH, and its go.mod asks for Go 1.19 or later; Ubuntu 20.04's golang-go
    package is Go 1.13. Among the commands the Go RUN runs, a curl fetches
    the archive, an echo piped into ``sha256sum -c -`` checks it and one tar
    unpacks it, in that order, no command between the check and the tar names
    the archive file, and each of the three failing alone fails the RUN. The
    RUN comes before any USER of its stage, and the stage's ENV
    instructions, replayed up to BoringSSL's clone, put the unpacked bin
    first and keep the base PATH.
    """
    check_unpacked_go(relative_path, BORINGSSL)


def test_quic_go_unpacks_a_checked_go_that_its_server_build_finds_on_its_path():
    """quic-go's build file installs a checked Go before it builds the server.

    quic-go's go.mod asks for Go 1.21; Ubuntu 20.04's golang-go package is
    Go 1.13. The Go RUN fetches, checks and unpacks the archive as lsquic's
    files do, and the stage's ENV instructions, replayed up to the RUN that
    builds the server, put the unpacked bin first and keep the base PATH.
    """
    check_unpacked_go(QUIC_GO_BUILDKIT, "go build")


# Each lsquic file's Go RUN picks the archive in a case on this variable: the
# word that sets the variable in the RUN (None when an ARG declares it), and
# the Go architecture each of its values takes.
GO_ARCH_CASES = [
    (
        "lsquic/Dockerfile",
        "DEB_ARCH",
        "DEB_ARCH=$(dpkg --print-architecture)",
        [("amd64", "amd64"), ("arm64", "arm64"), ("armhf", "armv6l")],
    ),
    (
        "lsquic/Dockerfile.buildkit",
        "TARGETARCH",
        None,
        [("amd64", "amd64"), ("arm64", "arm64"), ("arm", "armv6l")],
    ),
]
# quic_go's buildkit file picks its Go archive the same way, on TARGETARCH.
QUIC_GO_ARCH_CASE = (
    QUIC_GO_BUILDKIT,
    "TARGETARCH",
    None,
    [("amd64", "amd64"), ("arm64", "arm64"), ("arm", "armv6l")],
)
UNKNOWN_ARCHITECTURES = ["ppc64le", "386", ""]


def check_go_archive_choice(relative_path, variable, assignment, arms, tmp_path):
    """Each architecture gets its own archive and go.dev's sha256 for it.

    The plain file reads the image's architecture from dpkg; the buildkit
    file takes BuildKit's TARGETARCH. The RUN's ``case ... esac`` is run by
    sh for each value, with no other variable and an empty PATH: each known
    architecture sets the Go architecture and the sha256 of the archive the
    curl's URL then names, and any other value exits 1. Every command with a
    ``GO_ARCH=`` or ``GO_SHA256=`` word lies in one of the case's arms; the
    curl test runs the RUN on to its check, which catches a command that sets
    either another way.
    """
    stage, go_index, script = go_install(relative_path)
    run = stage[go_index]
    cases = [index for index, token in enumerate(script.tokens) if token == "case"]
    assert len(cases) == 1, script.tokens
    assert script.tokens[cases[0] + 1] == f"${variable}"
    assignments = [
        found.words
        for found in script.commands
        if any(word.startswith(f"{variable}=") for word in found.words)
    ]
    if assignment is None:
        assert assignments == []
        assert f"ARG {variable}" in stage[:go_index]
    else:
        assert assignments == [[assignment]]
        assert script.tokens.index(assignment) < cases[0]
    curls = [i for i, found in enumerate(script.commands) if found.words[0] == "curl"]
    assert len(curls) == 1 and len(script.commands[curls[0]].words) == 5, curls
    url = script.commands[curls[0]].words[4]

    case_nodes = [node for node in subtrees(script.tree) if node[0] == "case"]
    assert len(case_nodes) == 1, script.tree
    arm_spans = [span for span, _ in case_nodes[0][1]]
    go_assignments = [
        index
        for index, found in enumerate(script.commands)
        if any(word.startswith(("GO_ARCH=", "GO_SHA256=")) for word in found.words)
    ]
    outside_arms = [
        script.commands[index].words
        for index in go_assignments
        if not any(index in span for span in arm_spans)
    ]
    assert go_assignments and outside_arms == [], outside_arms
    checks = [
        i for i, found in enumerate(script.commands) if found.words[0] == "sha256sum"
    ]
    assert len(checks) == 1, script.commands
    assert not [i for i in go_assignments if curls[0] < i < checks[0]]

    start = run.index("case ")
    fragment = run[start : run.index("esac", start) + len("esac")]
    empty = tmp_path / "empty"
    empty.mkdir()

    def pick(value):
        return subprocess.run(
            ["/bin/sh", "-c", fragment + ' && printf "%s %s" "$GO_ARCH" "$GO_SHA256"'],
            env={variable: value, "PATH": str(empty)},
            capture_output=True,
            text=True,
            check=False,
        )

    for value, go_arch in arms:
        result = pick(value)
        assert result.returncode == 0, (value, result.stderr)
        picked, sha256 = result.stdout.split(" ")
        assert picked == go_arch
        archive = url.replace("${GO_ARCH}", picked).rsplit("/", 1)[1]
        assert GO_RELEASES.get(archive) == sha256, (value, archive)
    for value in UNKNOWN_ARCHITECTURES:
        assert pick(value).returncode == 1, value


@pytest.mark.parametrize(
    "relative_path, variable, assignment, arms",
    GO_ARCH_CASES,
    ids=[case[0] for case in GO_ARCH_CASES],
)
def test_lsquic_takes_the_go_archive_and_checksum_for_its_architecture(
    relative_path, variable, assignment, arms, tmp_path
):
    """Each lsquic file's Go RUN takes its architecture's archive and sha256."""
    check_go_archive_choice(relative_path, variable, assignment, arms, tmp_path)


def test_quic_go_takes_the_go_archive_and_checksum_for_its_architecture(tmp_path):
    """quic_go's Go RUN takes its target architecture's archive and sha256."""
    check_go_archive_choice(*QUIC_GO_ARCH_CASE, tmp_path)


# The status a stub curl exits with, which ends the Go RUN at its curl.
CURL_STOPS = 22
# Builtins that would let the Go RUN, run on this host, reach past its stubs:
# replace the shell, evaluate built text, read a file in, or run a program from
# the default PATH.
HOST_UNSAFE_PROGRAMS = {"exec", "eval", ".", "source", "command"}
# The stub programs that print something, dpkg among them although it runs
# inside an assignment's ``$(...)``, which ``Script`` does not list; every
# other program the Go RUN calls succeeds and prints nothing.
STUB_BODIES = {
    "dpkg": 'printf "%s\\n" "$IMAGE_ARCH"',
    "curl": f'for url; do :; done\nprintf "%s" "$url"\nexit {CURL_STOPS}',
}


def check_go_fetch(relative_path, variable, assignment, arms, tmp_path):
    """The whole Go RUN, run by sh, fetches and checks its own archive.

    Every program the RUN calls is a stub, alone on the PATH: dpkg prints
    the image's architecture, curl prints the last word it is given and
    fails, which ends the RUN there, and the others succeed. The buildkit
    file's TARGETARCH comes from the environment, as BuildKit's ARG does. So
    the architecture reaches the case, and the case's choice reaches the
    curl, in the RUN's own shell rather than in a subshell. A second run lets
    the curl succeed and stops at the check, whose stub prints the line it
    reads: the line names go.dev's sha256 for the case's archive, however a
    command before the check sets the sha256.

    The RUN runs on this host up to its check, in the test's directory, with
    no input. Its shell's builtins are real, so none of the commands it
    reaches may redirect, replace the shell, run a program off the PATH or
    set PATH; the test refuses those before it runs anything.
    """
    stage, go_index, script = go_install(relative_path)
    curls = [found.words for found in script.commands if found.words[0] == "curl"]
    assert len(curls) == 1, curls
    url = curls[0][-1]
    checks = [
        i for i, found in enumerate(script.commands) if found.words[0] == "sha256sum"
    ]
    assert len(checks) == 1, checks
    reached = [found.words for found in script.commands[: checks[0] + 1]]
    assert not [
        words
        for words in reached
        if words[0] in HOST_UNSAFE_PROGRAMS
        or any("<" in word or ">" in word or word.startswith("PATH=") for word in words)
    ], reached
    called = {
        found.words[0]
        for found in script.commands
        if not re.match(r"[A-Za-z_]\w*=", found.words[0])
        and found.words[0] not in NEVER_FAILS
    }
    programs = sorted(called | set(STUB_BODIES))
    assert not [program for program in programs if "/" in program], programs
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for program in programs:
        stub = stubs / program
        stub.write_text(f"#!/bin/sh\n{STUB_BODIES.get(program, 'exit 0')}\n")
        stub.chmod(0o755)

    def run_the_go_install(value):
        env = {"PATH": str(stubs), "IMAGE_ARCH": value}
        if assignment is None:
            env[variable] = value
        return subprocess.run(
            ["/bin/sh", "-c", script_text(stage[go_index])],
            env=env,
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )

    for value, go_arch in arms:
        result = run_the_go_install(value)
        assert result.returncode == CURL_STOPS, (value, result.stdout, result.stderr)
        assert result.stdout == url.replace("${GO_ARCH}", go_arch), value

    # On past the curl: the line the check reads names the case's sha256.
    (stubs / "curl").write_text("#!/bin/sh\nexit 0\n")
    (stubs / "sha256sum").write_text(
        f'#!/bin/sh\nread -r line; printf "%s\\n" "$line"\nexit {CURL_STOPS}\n'
    )
    archive_file = curls[0][-2]
    for value, go_arch in arms:
        result = run_the_go_install(value)
        archive = url.replace("${GO_ARCH}", go_arch).rsplit("/", 1)[1]
        assert result.returncode == CURL_STOPS, (value, result.stderr)
        assert result.stdout == f"{GO_RELEASES[archive]}  {archive_file}\n", value


@pytest.mark.parametrize(
    "relative_path, variable, assignment, arms",
    GO_ARCH_CASES,
    ids=[case[0] for case in GO_ARCH_CASES],
)
def test_lsquic_fetches_the_archive_its_architecture_picks(
    relative_path, variable, assignment, arms, tmp_path
):
    """Each lsquic file's Go RUN, run by sh, fetches and checks its own archive."""
    check_go_fetch(relative_path, variable, assignment, arms, tmp_path)


def test_quic_go_fetches_the_archive_its_architecture_picks(tmp_path):
    """quic_go's Go RUN, run by sh, fetches and checks its own archive."""
    check_go_fetch(*QUIC_GO_ARCH_CASE, tmp_path)


def test_lsquic_boringssl_cmake_names_the_unpacked_go():
    """BoringSSL's cmake is given the unpacked go, over a restored cache's.

    The buildkit file restores BoringSSL's CMakeCache.txt from a cache mount
    keyed by platform only, and find_program keeps a cached GO_EXECUTABLE; a
    ``-D`` on the cmake command line replaces it.
    """
    relative_path = "lsquic/Dockerfile.buildkit"
    _, _, go = go_install(relative_path)
    tars = [found.words for found in go.commands if found.words[:2] == ["tar", "-C"]]
    assert len(tars) == 1, tars
    go_root = tars[0][2]
    boringssl = [
        script
        for script in scripts_in(relative_path)
        if any(f.words[:3] == ["git", "clone", BORINGSSL] for f in script.commands)
    ]
    assert len(boringssl) == 1
    script = boringssl[0]
    ran = script.status(default=True)[1]
    cmakes = [
        script.commands[index].words
        for index in sorted(ran)
        if script.commands[index].words[0] == "cmake"
    ]

    assert len(cmakes) == 1, cmakes
    assert f"-DGO_EXECUTABLE={go_root}/go/bin/go" in cmakes[0]


@pytest.mark.parametrize(
    "relative_path, requires_buildkit",
    [("lsquic/Dockerfile", False), ("lsquic/Dockerfile.buildkit", True)],
    ids=LSQUIC_DOCKERFILES,
)
def test_only_the_lsquic_buildkit_file_asks_for_a_buildkit_build(
    relative_path, requires_buildkit, make_builder
):
    """The plain file, comments included, names no BuildKit feature.

    The builder reads the whole file for BuildKit flags and platform
    arguments, such as an ``ARG TARGETARCH`` even in a comment; one match
    makes PANTHER build Dockerfile.buildkit whenever buildx is installed,
    even with use_buildx off. So the plain file takes its architecture from
    dpkg.
    """
    builder, _ = make_builder(buildx_available=False)

    found = builder._dockerfile_requires_buildkit(QUIC_IUTS / relative_path)

    assert found is requires_buildkit


# --- the CMake that quiche's BoringSSL build needs ----------------------------

QUICHE_DOCKERFILES = ["quiche/Dockerfile", "quiche/Dockerfile.buildkit"]
# The base image's Dockerfiles, whose final stage every IUT image builds from.
BASE_DOCKERFILES = [
    QUIC_IUTS.parents[1] / "Dockerfile",
    QUIC_IUTS.parents[1] / "Dockerfile.buildkit",
]


def base_stages(dockerfile):
    """Return a base Dockerfile's stages, by name, as (FROM image, RUN texts)."""
    stages = {}
    pending = ""
    current = None
    for line in dockerfile.read_text().splitlines():
        if line.strip().startswith("#"):
            continue
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        instruction = (pending + line).strip()
        pending = ""
        words = instruction.split()
        if words and words[0].upper() == "FROM":
            image = [word for word in words[1:] if not word.startswith("--")][0]
            current = stages.setdefault(words[-1], (image, []))
        elif words and words[0].upper() == "RUN" and current is not None:
            current[1].append(instruction)
    return stages


# apt-get's options that take the next word as their value.
APT_GET_VALUE_OPTIONS = {
    "-o",
    "--option",
    "-c",
    "--config-file",
    "-t",
    "--target-release",
    "-a",
    "--host-architecture",
}
# The packages BoringSSL's build takes from the base image.
CMAKE_AND_COMPILERS = {"cmake", "build-essential", "gcc", "g++"}


def apt_get_action(words):
    """Return an apt-get command's action and the packages it names.

    Leading ``NAME=value`` assignments are skipped; the action is the first
    word after ``apt-get`` that is neither an option nor an option's value,
    and the packages are the words after it that are not options.

    Returns:
        ``(action, packages)``, or ``(None, set())`` for any other command.
    """
    while words and re.match(r"[A-Za-z_]\w*=", words[0]):
        words = words[1:]
    if words[:1] != ["apt-get"]:
        return None, set()
    index = 1
    while index < len(words) and words[index].startswith("-"):
        index += 2 if words[index] in APT_GET_VALUE_OPTIONS else 1
    if index >= len(words):
        return None, set()
    return words[index], {word for word in words[index + 1 :] if word[:1] != "-"}


def installs_cmake_and_compilers(run_texts):
    """Return whether a stage's RUNs leave cmake and C and C++ compilers installed.

    Only the commands each RUN's script runs are read (``Script``), in order,
    and a command counts only when it is an ``apt-get`` whose action is
    ``install``, ``remove`` or ``purge`` (``apt-get -y install`` and a
    ``DEBIAN_FRONTEND=...`` prefix included): an install that is echoed, or
    that sits in a ``case`` arm, does not. The compilers are the
    build-essential package, or gcc and g++. A later remove or purge of
    cmake, build-essential, gcc or g++ undoes the install.
    """
    installed = False
    for text in run_texts:
        script = Script(text, None)
        for index in sorted(script.status(default=True)[1]):
            action, packages = apt_get_action(script.commands[index].words)
            if action == "install":
                compilers = "build-essential" in packages or {"gcc", "g++"} <= packages
                if "cmake" in packages and compilers:
                    installed = True
            elif action in ("remove", "purge") and packages & CMAKE_AND_COMPILERS:
                installed = False
    return installed


@pytest.mark.parametrize("relative_path", QUICHE_DOCKERFILES)
def test_quiche_builds_boringssl_with_the_base_images_packaged_cmake(relative_path):
    """No quiche file fetches a CMake: the base image's packaged one serves.

    BoringSSL at quiche's pin asks for CMake 3.5 or later and a C and a C++
    compiler. The base image installs cmake and build-essential from the
    distribution, for the architecture the image is built for, in each stage
    that starts from a distribution image; the others, its final stage
    included, start from one of its own stages. So neither quiche file needs
    an architecture of its own for CMake. The install is read as a command
    the RUN runs, an ``apt-get`` install with cmake and build-essential (or
    gcc and g++) among its packages, that no later ``apt-get`` remove or
    purge in the stage undoes.
    """
    runs = runs_in(relative_path)

    assert not [run for run in runs if "cmake" in run.lower()]
    for dockerfile in BASE_DOCKERFILES:
        stages = base_stages(dockerfile)
        modes = re.findall(r"^ARG RUNTIME_MODE=(\S+)$", dockerfile.read_text(), re.M)
        assert stages["final"][0] == "${RUNTIME_MODE}"
        assert set(modes) == {"minimal"}
        for name in ("builder", "minimal", "debug", "profile"):
            assert name in stages, (dockerfile.name, name)
        for name, (image, run_texts) in stages.items():
            if name == "final" or image in stages:
                continue
            assert installs_cmake_and_compilers(run_texts), (dockerfile.name, name)


@pytest.mark.parametrize(
    "relative_path, requires_buildkit",
    [("quiche/Dockerfile", False), ("quiche/Dockerfile.buildkit", True)],
    ids=QUICHE_DOCKERFILES,
)
def test_only_the_quiche_buildkit_file_asks_for_a_buildkit_build(
    relative_path, requires_buildkit, make_builder
):
    """The plain quiche file, comments included, names no BuildKit feature.

    One BuildKit flag or platform argument in it would make PANTHER build
    Dockerfile.buildkit whenever buildx is installed, even with use_buildx
    off.
    """
    builder, _ = make_builder(buildx_available=False)

    found = builder._dockerfile_requires_buildkit(QUIC_IUTS / relative_path)

    assert found is requires_buildkit


# --- the tools quinn's build takes from the base image ------------------------

QUINN_DOCKERFILES = ["quinn/Dockerfile", "quinn/Dockerfile.buildkit"]


@pytest.mark.parametrize("relative_path", QUINN_DOCKERFILES)
def test_quinn_fetches_no_cmake_installer_and_runs_no_wget(relative_path):
    """No quinn file fetches a CMake of its own, or runs wget.

    The base image installs cmake and build-essential from the distribution,
    for the architecture the image is built for (quiche's test reads that
    install), and its default final stage, ``minimal``, installs no wget.
    """
    runs = runs_in(relative_path)
    commands = [
        found.words for script in scripts_in(relative_path) for found in script.commands
    ]

    assert not [run for run in runs if "cmake" in run.lower()]
    assert not [words for words in commands if "wget" in words]


@pytest.mark.parametrize(
    "relative_path, requires_buildkit",
    [("quinn/Dockerfile", False), ("quinn/Dockerfile.buildkit", True)],
    ids=QUINN_DOCKERFILES,
)
def test_only_the_quinn_buildkit_file_asks_for_a_buildkit_build(
    relative_path, requires_buildkit, make_builder
):
    """The plain quinn file, comments included, names no BuildKit feature.

    One BuildKit flag or platform argument in it would make PANTHER build
    Dockerfile.buildkit whenever buildx is installed, even with use_buildx
    off.
    """
    builder, _ = make_builder(buildx_available=False)

    found = builder._dockerfile_requires_buildkit(QUIC_IUTS / relative_path)

    assert found is requires_buildkit

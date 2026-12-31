"""gdb's debug_symbols and optimization_level reach the IUT's image build.

The gdb entry whose wrapper runs on a service
(``TestConfig.environment_wrapping``) turns its two fields into compile flags:
``-g`` when debug_symbols is true and ``-O<level>`` when optimization_level is
set. The
service manager hands them to the builder only when the build file it will
use declares ``ARG DEBUG_CFLAGS``. Both build paths then pass them as the
``DEBUG_CFLAGS`` build argument and give the image its own tag, with a suffix
right after the runtime mode; the base image's tag never carries them. With
no flags, the tag and the build arguments are what they were, and a
``DEBUG_CFLAGS`` in the user build arguments is dropped with a WARNING. A
service that runs a prebuilt image looks for the flagged tag first and falls
back to the plain one with a WARNING.

The eight build files that take the flags declare the ARG in the stage that
compiles, give it to every cmake (or gcc) that builds the IUT and, in the
picoquic images, picotls, and not to lsquic's BoringSSL. ``sh`` shows that the
cmake text adds three arguments when the flags are set and none when they are
empty, and runs lsquic's own build step with stand-ins for cmake and make: a
flagged build neither restores nor saves its object cache. Nothing here calls
Docker.
"""

import io
import logging
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import docker.errors
import pytest
import yaml

import panther.plugins.services.iut
from panther.config import ConfigurationManager
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import DockerConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.docker_builder.tag_generator import generate_image_tag
from panther.plugins.core.plugin_decorators import get_config_model
from tests._dockerfile_text import dockerfile_instructions

SUBPROCESS_RUN = "panther.core.docker_builder.docker_builder.subprocess.run"
SUBPROCESS_POPEN = "panther.core.docker_builder.docker_builder.subprocess.Popen"
DOCKER_MODULE = "panther.core.docker_builder.docker_builder.docker"
MIXIN_BUILDER = (
    "panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin."
    "DockerBuilder"
)
LAZY_BUILDER = "panther.core.docker_builder.docker_builder.DockerBuilder"
BASE_IMAGE = "panther_base_service"
DECLARES_THE_ARG = 'FROM ubuntu:22.04\nARG DEBUG_CFLAGS=""\nRUN cc ${DEBUG_CFLAGS}\n'
TAKES_NO_FLAGS = "FROM ubuntu:22.04\n# ARG DEBUG_CFLAGS is not declared here\n"


# --- the tag ------------------------------------------------------------------


@pytest.mark.parametrize(
    "flags, suffix",
    [("-g -O0", "-g-o0"), ("-g", "-g"), ("-O2", "-o2"), ("-g -Og", "-g-og")],
)
def test_the_flags_give_the_image_a_tag_of_its_own(flags, suffix):
    tag = generate_image_tag(
        "picoquic",
        "rfc9000",
        "latest",
        runtime_mode="debug",
        target_platform="linux/amd64",
        debug_cflags=flags,
    )

    assert tag == f"picoquic-rfc9000:latest-debug{suffix}-linux-amd64"


def test_no_flags_keep_the_tag_and_a_fork_suffix_stays_last():
    plain = generate_image_tag(
        "picoquic", "rfc9000", "latest", runtime_mode="debug", target_platform="x"
    )

    assert plain == "picoquic-rfc9000:latest-debug-x"
    empty = generate_image_tag(
        "picoquic",
        "rfc9000",
        "latest",
        runtime_mode="debug",
        target_platform="x",
        debug_cflags="",
    )
    assert empty == plain
    forked = generate_image_tag(
        "picoquic",
        "rfc9000",
        "latest",
        runtime_mode="debug",
        target_platform="x",
        source_repository="https://example.org/fork.git",
        debug_cflags="-g -O0",
    )
    assert re.fullmatch(r"picoquic-rfc9000:latest-debug-g-o0-x-src[0-9a-f]{8}", forked)


def test_every_pair_of_fields_gets_a_tag_of_its_own():
    flag_sets = [
        " ".join(([symbols] if symbols else []) + ([f"-{level}"] if level else []))
        for symbols in ("-g", "")
        for level in (None, "O0", "O1", "O2", "O3", "Os", "Og")
    ]
    tags = [
        generate_image_tag(
            "picoquic", "rfc9000", "latest", runtime_mode="debug", debug_cflags=flags
        )
        for flags in flag_sets
    ]

    assert len(set(tags)) == len(tags) == 14


# --- the builder, on both paths ------------------------------------------------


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
        self.calls.append(list(cmd))
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )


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
    # Stopped last first: a test that builds twice stacks two patches.
    for subprocess_patch in reversed(patches):
        subprocess_patch.stop()


@pytest.fixture
def watch(caplog):
    """Attach caplog's handler to a logger, whatever its propagation.

    PANTHER's logger factory may turn a logger's propagation off, so the
    handler goes on the logger itself, which logs INFO and above meanwhile.
    """
    watched = []

    def attach(logger):
        watched.append((logger, logger.level))
        logger.addHandler(caplog.handler)
        logger.setLevel(logging.INFO)

    yield attach
    for logger, level in reversed(watched):
        logger.removeHandler(caplog.handler)
        logger.setLevel(level)


def build_on(path, make_builder, tmp_path, config, watch=None):
    """Build on one path; return the tag and the build arguments Docker gets.

    ``watch``, when given, is called with the builder's logger first.
    """
    dockerfile = tmp_path / "Dockerfile"
    if path == "regular":
        builder, _ = make_builder(buildx_available=False)
        if watch:
            watch(builder.logger)
        dockerfile.write_text(DECLARES_THE_ARG)
        tag = builder.build_image(
            impl_name="picoquic",
            version="rfc9000",
            dockerfile_path=dockerfile,
            context_path=tmp_path,
            config=config,
        )
        call = builder.client.images.build.call_args.kwargs
        assert call["tag"] == tag
        return tag, call["buildargs"]
    builder, cli = make_builder(buildx_available=True)
    if watch:
        watch(builder.logger)
    # A cache mount makes the builder take the Buildx path.
    dockerfile.write_text(
        DECLARES_THE_ARG + "RUN --mount=type=cache,target=/var/cache/apt true\n"
    )
    builder.client.images.get.side_effect = None
    builder.client.images.get.return_value = MagicMock(id="sha256:built")
    tag = builder.build_image(
        impl_name="picoquic",
        version="rfc9000",
        dockerfile_path=dockerfile,
        context_path=tmp_path,
        config=config,
    )
    builder.client.images.build.assert_not_called()
    builds = [c for c in cli.calls if c[:3] == ["docker", "buildx", "build"]]
    assert len(builds) == 1, cli.calls
    command = builds[0]
    assert command[command.index("--tag") + 1] == tag
    arguments = [command[i + 1] for i, a in enumerate(command) if a == "--build-arg"]
    return tag, dict(argument.split("=", 1) for argument in arguments)


def build_config(**extra):
    return {
        "build_mode": "",
        "runtime_mode": "debug",
        "z3_source": "local",
        "commit": "abc123",
        "dependencies": {},
        **extra,
    }


BOTH_PATHS = pytest.mark.parametrize("path", ["regular", "buildx"])


@BOTH_PATHS
def test_the_builder_passes_the_flags_and_tags_the_image_for_them(
    path, make_builder, tmp_path
):
    tag, arguments = build_on(
        path, make_builder, tmp_path, build_config(debug_cflags="-g -O0")
    )

    assert "-debug-g-o0-" in tag
    assert arguments["DEBUG_CFLAGS"] == "-g -O0"
    assert arguments["RUNTIME_MODE"] == "debug"
    # The base image is the plain debug one.
    assert arguments["BASE_IMAGE"].startswith(f"{BASE_IMAGE}:latest-debug-")
    assert "g-o0" not in arguments["BASE_IMAGE"]


@BOTH_PATHS
def test_two_levels_build_two_images(path, make_builder, tmp_path):
    tags = []
    for flags in ("-g -O0", "-g -O2"):
        tag, arguments = build_on(
            path, make_builder, tmp_path, build_config(debug_cflags=flags)
        )
        assert arguments["DEBUG_CFLAGS"] == flags
        tags.append(tag)

    assert tags[0] != tags[1]


@BOTH_PATHS
def test_without_flags_a_user_debug_cflags_is_dropped_with_a_warning(
    path, make_builder, tmp_path, caplog, watch
):
    plain_tag, plain_arguments = build_on(path, make_builder, tmp_path, build_config())
    user = {"resolved_docker": {"build_args": {"DEBUG_CFLAGS": "-O3", "KEEP": "1"}}}

    tag, arguments = build_on(
        path, make_builder, tmp_path, build_config(**user), watch=watch
    )

    assert tag == plain_tag
    assert "DEBUG_CFLAGS" not in plain_arguments
    assert "DEBUG_CFLAGS" not in arguments
    assert arguments["KEEP"] == "1"
    warnings = [r for r in caplog.records if "DEBUG_CFLAGS" in r.getMessage()]
    # build_image warns once; the Buildx path it calls drops the value quietly.
    assert [r.levelname for r in warnings] == ["WARNING"]


@BOTH_PATHS
def test_with_flags_gdbs_value_wins_over_a_user_debug_cflags(
    path, make_builder, tmp_path
):
    user = {"resolved_docker": {"build_args": {"DEBUG_CFLAGS": "-O3"}}}

    tag, arguments = build_on(
        path, make_builder, tmp_path, build_config(debug_cflags="-g", **user)
    )

    assert arguments["DEBUG_CFLAGS"] == "-g"
    assert "-debug-g-" in tag


# --- the service manager --------------------------------------------------------


class PicoquicLikeService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager, and an event log."""

    def __init__(self, test_config, service_name, global_config=None):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = service_name
        self.global_config = global_config
        self.service_config_to_test = test_config.services[service_name]
        self.test_case = SimpleNamespace(test_config=test_config)
        self.events = []

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        self.events.append(event)


SERVICES = {
    "server": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    },
    "client": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {
            "name": "quic",
            "version": "rfc9000",
            "role": "client",
            "target": "server",
        },
    },
    "off": {
        "implementation": {
            "name": "picoquic",
            "type": "iut",
            "debug_compatible": False,
        },
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    },
    "ivy": {
        "implementation": {"name": "picoquic", "type": "testers"},
        "protocol": {
            "name": "quic",
            "version": "rfc9000",
            "role": "client",
            "target": "server",
        },
    },
}


def load_test(tmp_path, execution_environment, **service_fields):
    """Load one test through the configuration manager, as a run does."""
    services = {name: dict(fields) for name, fields in SERVICES.items()}
    for name, fields in service_fields.items():
        services[name] = {**services[name], **fields}
    test = {
        "name": "t1",
        "network_environment": {"type": "docker_compose"},
        "execution_environment": execution_environment,
        "services": services,
        "steps": {"wait": 5},
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump({"tests": [test]}))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    return experiment.tests[0]


@pytest.fixture
def service_builder(make_builder):
    """The real builder behind the service manager; the base image is not built."""
    real, _ = make_builder(buildx_available=False)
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


def plugin_manager_for(tmp_path, dockerfile_text):
    """A plugin manager whose picoquic plugin folder holds one plain Dockerfile."""
    folder = tmp_path / "plugin"
    folder.mkdir()
    (folder / "picoquic.py").write_text("")
    (folder / "Dockerfile").write_text(dockerfile_text)
    picoquic = SimpleNamespace(path=str(folder / "picoquic.py"))
    environment = SimpleNamespace(runtime_mode="debug")
    return SimpleNamespace(
        get_plugin=lambda name: picoquic if name == "picoquic" else environment,
        experiment_context=None,
    )


def built(real):
    """Return the tag and build arguments of the one image Docker built."""
    call = real.client.images.build.call_args.kwargs
    return call["tag"], call["buildargs"]


GDB = {"type": "gdb"}
STRACE = {"type": "strace"}
# (execution environments, service, flags its image gets or None, id)
WRAPPING_CASES = [
    ([GDB], "server", "-g", "default-gdb"),
    ([{**GDB, "optimization_level": "O0"}], "server", "-g -O0", "level-O0"),
    (
        [{**GDB, "debug_symbols": False, "optimization_level": "O2"}],
        "server",
        "-O2",
        "no-symbols-O2",
    ),
    ([{**GDB, "debug_symbols": False}], "server", None, "no-symbols-no-level"),
    ([STRACE, GDB], "server", "-g", "gdb-wraps-last"),
    ([GDB, STRACE], "server", None, "strace-wraps-last"),
    ([{**GDB, "services": ["client"]}], "client", "-g", "listed-service"),
    ([{**GDB, "services": ["client"]}], "server", None, "unlisted-service"),
    ([GDB], "ivy", None, "tester"),
    ([{**GDB, "services": ["ivy"]}], "ivy", "-g", "listed-tester"),
    ([GDB], "off", None, "debug-compatible-false"),
    (
        [GDB, {"type": "iterations", "iterations": 3}],
        "server",
        None,
        "iterations-wraps-last",
    ),
    (
        [GDB, {"type": "iterations", "iterations": 1}],
        "server",
        "-g",
        "iterations-runs-once",
    ),
    ([], "server", None, "no-environment"),
]


@pytest.mark.parametrize(
    "environments, service_name, flags",
    [case[:3] for case in WRAPPING_CASES],
    ids=[case[3] for case in WRAPPING_CASES],
)
def test_the_running_gdb_entry_decides_the_flags(
    environments, service_name, flags, service_builder, tmp_path
):
    real, builder = service_builder
    test_config = load_test(tmp_path, environments)
    service = PicoquicLikeService(test_config, service_name)

    service.prepare(plugin_manager_for(tmp_path, DECLARES_THE_ARG))

    tag, arguments = built(real)
    assert service.docker_image_tag == tag
    assert arguments.get("DEBUG_CFLAGS") == flags
    plain = real.generate_image_tag(
        impl_name="picoquic",
        version="rfc9000",
        tag_version="latest",
        runtime_mode=service.runtime_mode,
        target_platform=real.get_target_platform(),
        z3_source="local",
    )
    if flags is None:
        assert tag == plain
    else:
        assert tag != plain
        assert tag == real.generate_image_tag(
            impl_name="picoquic",
            version="rfc9000",
            tag_version="latest",
            runtime_mode=service.runtime_mode,
            target_platform=real.get_target_platform(),
            z3_source="local",
            debug_cflags=flags,
        )


def test_the_first_gdb_entry_decides_when_a_second_is_added_in_place(
    service_builder, tmp_path
):
    real, _ = service_builder
    # Loading refuses a repeated type; a list changed in place is not checked,
    # and a run gives both entries the first one's settings.
    test_config = load_test(tmp_path, [{**GDB, "optimization_level": "O1"}])
    second = load_test(tmp_path, [{**GDB, "optimization_level": "O2"}])
    test_config.execution_environment.extend(second.execution_environment)
    service = PicoquicLikeService(test_config, "server")

    service.prepare(plugin_manager_for(tmp_path, DECLARES_THE_ARG))

    assert [
        entry.optimization_level for entry in test_config.execution_environment
    ] == ["O1", "O2"]
    assert built(real)[1].get("DEBUG_CFLAGS") == "-g -O1"


def test_an_entry_built_without_the_loader_gets_gdbs_own_defaults(
    service_builder, tmp_path
):
    real, _ = service_builder
    loaded = load_test(tmp_path, [GDB])
    # Built directly, the entry holds no debug_symbols or optimization_level.
    direct = TestConfig(
        name="t1",
        network_environment={"type": "docker_compose"},
        execution_environment=[GDB],
        services=loaded.services,
    )
    defaults = get_config_model("gdb", "execution_environment")()
    expected = " ".join(
        (["-g"] if defaults.debug_symbols else [])
        + ([f"-{defaults.optimization_level}"] if defaults.optimization_level else [])
    )
    service = PicoquicLikeService(direct, "server")

    service.prepare(plugin_manager_for(tmp_path, DECLARES_THE_ARG))

    assert not hasattr(direct.execution_environment[0], "optimization_level")
    assert built(real)[1].get("DEBUG_CFLAGS") == expected == "-g"


@pytest.mark.parametrize(
    "dockerfile_text, flags",
    [(DECLARES_THE_ARG, "-g"), (TAKES_NO_FLAGS, None)],
    ids=["declares-the-arg", "takes-no-flags"],
)
def test_a_build_file_without_the_arg_runs_as_built(
    dockerfile_text, flags, service_builder, tmp_path, caplog, watch
):
    real, _ = service_builder
    service = PicoquicLikeService(load_test(tmp_path, [GDB]), "server")
    watch(service.logger)

    service.prepare(plugin_manager_for(tmp_path, dockerfile_text))

    tag, arguments = built(real)
    assert arguments.get("DEBUG_CFLAGS") == flags
    assert service.docker_image_tag == tag
    as_built = [r for r in caplog.records if "as built" in r.getMessage()]
    if flags is None:
        assert [r.levelname for r in as_built] == ["INFO"]
    else:
        assert as_built == []


def test_the_buildx_file_decides_when_buildx_is_on(service_builder, tmp_path):
    real, _ = service_builder
    manager = plugin_manager_for(tmp_path, TAKES_NO_FLAGS)
    (tmp_path / "plugin" / "Dockerfile.buildkit").write_text(DECLARES_THE_ARG)
    global_config = SimpleNamespace(docker=DockerConfig(use_buildx=True))
    service = PicoquicLikeService(
        load_test(tmp_path, [GDB]), "server", global_config=global_config
    )

    service.prepare(manager)

    assert built(real)[1].get("DEBUG_CFLAGS") == "-g"


def prebuilt_service(tmp_path, present, real):
    """A gdb-wrapped service on a prebuilt image; only ``present`` tags exist."""

    def get(tag):
        if tag in present:
            return MagicMock(id="sha256:present")
        raise docker.errors.ImageNotFound(tag)

    real.client.images.get.side_effect = get
    test_config = load_test(tmp_path, [GDB], server={"build_from_source": False})
    return PicoquicLikeService(test_config, "server")


def prebuilt_tags(real, runtime_mode):
    return [
        real.generate_image_tag(
            impl_name="picoquic",
            version="rfc9000",
            tag_version="latest",
            runtime_mode=runtime_mode,
            target_platform=real.get_target_platform(),
            z3_source="local",
            **flags,
        )
        for flags in ({"debug_cflags": "-g"}, {})
    ]


@pytest.mark.parametrize("flagged_present", [True, False], ids=["flagged", "plain"])
def test_a_prebuilt_image_falls_back_to_the_plain_debug_tag(
    flagged_present, service_builder, tmp_path, caplog, watch
):
    real, _ = service_builder
    flagged, plain = prebuilt_tags(real, "debug")
    service = prebuilt_service(
        tmp_path, {flagged, plain} if flagged_present else {plain}, real
    )
    watch(service.logger)

    service.prepare(plugin_manager_for(tmp_path, DECLARES_THE_ARG))

    real.client.images.build.assert_not_called()
    fallback = [r for r in caplog.records if "do not apply" in r.getMessage()]
    if flagged_present:
        assert service.docker_image_tag == flagged
        assert fallback == []
    else:
        assert service.docker_image_tag == plain
        assert [r.levelname for r in fallback] == ["WARNING"]


# --- the build files -------------------------------------------------------------

IUTS = Path(panther.plugins.services.iut.__file__).parent
#: The cmake text that adds gdb's flags, and only when they are set.
FLAGS_TEXT = (
    '${DEBUG_CFLAGS:+-DCMAKE_BUILD_TYPE=Debug "-DCMAKE_C_FLAGS_DEBUG=${DEBUG_CFLAGS}"'
    ' "-DCMAKE_CXX_FLAGS_DEBUG=${DEBUG_CFLAGS}"}'
)
#: Each build file that takes the flags, and how many cmake calls carry them.
CMAKE_FILES = [
    ("quic/picoquic/Dockerfile.buildkit", 2),
    ("quic/picoquic/Dockerfile", 2),
    ("quic/picoquic_shadow/Dockerfile.buildkit", 2),
    ("quic/picoquic_shadow/Dockerfile", 2),
    ("quic/lsquic/Dockerfile.buildkit", 1),
    ("quic/lsquic/Dockerfile", 1),
]
GCC_FILES = [
    "minip/ping_pong/Dockerfile.buildkit",
    "minip/ping_pong/Dockerfile",
]
FLAG_FILES = [path for path, _ in CMAKE_FILES] + GCC_FILES


def instructions(relative_path):
    """Return the file's instructions, continued lines joined, comments dropped."""
    return dockerfile_instructions(IUTS / relative_path)


def compiles(instruction):
    """Return whether a RUN runs cmake or gcc (not a gcc-<arch> package name)."""
    return instruction.startswith("RUN ") and re.search(
        r"(?<![\w-])(cmake|gcc)(?=\s)", instruction
    )


@pytest.mark.parametrize("relative_path", FLAG_FILES)
def test_the_arg_is_declared_in_the_compiling_stage_before_its_first_compile(
    relative_path,
):
    found = instructions(relative_path)
    declared = [i for i, text in enumerate(found) if text == 'ARG DEBUG_CFLAGS=""']
    compiling = [i for i, text in enumerate(found) if compiles(text)]
    stages = [i for i, text in enumerate(found) if text.startswith("FROM ")]

    assert len(declared) == 1, relative_path
    flagged = [i for i in compiling if i > declared[0]]
    assert flagged, relative_path
    # No FROM between the ARG and the compiles it serves.
    assert not [i for i in stages if declared[0] < i < flagged[-1]]
    if relative_path.startswith("quic/lsquic/"):
        # BoringSSL's step comes first and keeps its layer.
        assert [i for i in compiling if i < declared[0]] == [compiling[0]]
        assert "boringssl" in found[compiling[0]]
    else:
        assert [i for i in compiling if i < declared[0]] == []


@pytest.mark.parametrize("relative_path, count", CMAKE_FILES)
def test_every_cmake_of_the_iut_and_picotls_takes_the_flags(relative_path, count):
    cmakes = [
        segment
        for text in instructions(relative_path)
        if text.startswith("RUN ")
        for segment in re.split(r"&&|;", text)
        if re.search(r"(^|\s)cmake\s", segment)
    ]
    flagged = [segment for segment in cmakes if FLAGS_TEXT in segment]

    assert len(flagged) == count, cmakes
    for segment in cmakes:
        if segment not in flagged:
            # Only lsquic's BoringSSL cmake goes without them.
            assert relative_path.startswith("quic/lsquic/"), segment
            assert "GO_EXECUTABLE" in segment or segment.strip() == "cmake ."


@pytest.mark.parametrize("relative_path", GCC_FILES)
def test_ping_pong_compiles_both_programs_with_the_flags(relative_path):
    (run,) = [text for text in instructions(relative_path) if compiles(text)]

    assert re.findall(r"gcc \$\{DEBUG_CFLAGS\} \S+\.c", run) == [
        "gcc ${DEBUG_CFLAGS} miniP_client.c",
        "gcc ${DEBUG_CFLAGS} miniP_server.c",
    ]


@pytest.mark.parametrize(
    "flags, words",
    [
        (
            "-g -O0",
            [
                "-DCMAKE_BUILD_TYPE=Debug",
                "-DCMAKE_C_FLAGS_DEBUG=-g -O0",
                "-DCMAKE_CXX_FLAGS_DEBUG=-g -O0",
            ],
        ),
        (
            "-g",
            [
                "-DCMAKE_BUILD_TYPE=Debug",
                "-DCMAKE_C_FLAGS_DEBUG=-g",
                "-DCMAKE_CXX_FLAGS_DEBUG=-g",
            ],
        ),
        ("", []),
    ],
    ids=["g-O0", "g", "empty"],
)
def test_sh_turns_the_cmake_text_into_three_arguments_or_none(flags, words):
    result = subprocess.run(
        ["/bin/sh", "-c", f'set -- {FLAGS_TEXT}; printf \'%s\\n\' "$#" "$@"'],
        env={"PATH": "/usr/bin:/bin", "DEBUG_CFLAGS": flags},
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.splitlines() == [str(len(words)), *words]


LSQUIC_BUILD_STEP = "cmake $CMAKE_ARGS -DBORINGSSL_DIR=/opt/boringssl/ ."
LSQUIC_DEFAULT = "https://github.com/litespeedtech/lsquic.git"
CMAKE_STAND_IN = """\
#!/bin/sh
for word in "$@"; do printf 'cmake arg %s\\n' "$word" >> "$STUB_LOG"; done
[ -f CMakeCache.txt ] || printf 'configured by this build\\n' > CMakeCache.txt
mkdir -p CMakeFiles && printf 'compiled by this build\\n' > CMakeFiles/object.o
printf 'all:\\n' > Makefile
"""
MAKE_STAND_IN = """\
#!/bin/sh
printf 'make %s\\n' "$*" >> "$STUB_LOG"
"""


def run_lsquic_build_step(root, flags):
    """Run lsquic's own build step with the image's /opt and /tmp under root."""
    (script,) = [
        text[len("RUN ") :]
        for text in instructions("quic/lsquic/Dockerfile.buildkit")
        if text.startswith("RUN ") and LSQUIC_BUILD_STEP in text
    ]
    while script.startswith("--"):
        script = script.split(None, 1)[1]
    script = re.sub(r"(?<![\w./])/(opt|tmp)(?![\w.-])", rf"{root}/\1", script)
    stubs = root / "stand-ins"
    stubs.mkdir()
    for name, body in (("cmake", CMAKE_STAND_IN), ("make", MAKE_STAND_IN)):
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    (root / "opt/lsquic").mkdir(parents=True)
    cache = root / "tmp/lsquic-build/cmake_cache"
    cache.mkdir(parents=True)
    (cache / "CMakeCache.txt").write_text("configured by an earlier build\n")
    log = root / "stand-ins.log"
    log.write_text("")
    result = subprocess.run(
        ["/bin/sh", "-c", script],
        cwd=root,
        env={
            "PATH": f"{stubs}:/usr/bin:/bin",
            "STUB_LOG": str(log),
            "TARGETARCH": "amd64",
            "SOURCE_REPOSITORY": LSQUIC_DEFAULT,
            "DEBUG_CFLAGS": flags,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return log.read_text().splitlines(), root / "opt/lsquic", cache


@pytest.mark.parametrize("flags", ["", "-g -O0"], ids=["plain", "flagged"])
def test_a_flagged_lsquic_build_neither_restores_nor_saves_its_object_cache(
    flags, tmp_path
):
    log, build, cache = run_lsquic_build_step(tmp_path, flags)

    restored = (build / "CMakeCache.txt").read_text()
    saved = (cache / "CMakeCache.txt").read_text()
    # Only the build's own cmake writes a Makefile; a save copies it.
    assert saved == "configured by an earlier build\n"
    if flags:
        assert restored == "configured by this build\n"
        assert sorted(path.name for path in cache.iterdir()) == ["CMakeCache.txt"]
        assert "cmake arg -DCMAKE_BUILD_TYPE=Debug" in log
        assert "cmake arg -DCMAKE_C_FLAGS_DEBUG=-g -O0" in log
        assert "cmake arg -DCMAKE_CXX_FLAGS_DEBUG=-g -O0" in log
    else:
        assert restored == "configured by an earlier build\n"
        assert (cache / "Makefile").read_text() == "all:\n"
        assert not [line for line in log if "DEBUG" in line]

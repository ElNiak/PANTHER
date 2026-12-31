"""Each service's image, and the base under it, takes the runtime mode it needs.

An execution environment's plugin declares the runtime mode its tool needs:
minimal, debug (gdb, valgrind and strace) or profile (debug and the
profilers). A service's image takes the largest mode among the listed
environments that wrap that service, and minimal when none does. A service's
own ``runtime_mode`` replaces that choice. The base image PANTHER builds for
the service is the one its build names in ``BASE_IMAGE``.

Each test loads a configuration as a run does and drives ``prepare()`` with
the real DockerBuilder over a mock daemon; the modes come from the shipped
plugins. Nothing here calls Docker.
"""

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import docker.errors
import pytest
import yaml

from panther.config import ConfigurationManager
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.plugins.core.plugin_discovery import PluginDiscovery

SUBPROCESS_RUN = "panther.core.docker_builder.docker_builder.subprocess.run"
DOCKER_MODULE = "panther.core.docker_builder.docker_builder.docker"
# The mixin reaches DockerBuilder through its module-level name and, for the
# docker_builder property, through the defining module: both are replaced.
MIXIN_BUILDER = (
    "panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin."
    "DockerBuilder"
)
LAZY_BUILDER = "panther.core.docker_builder.docker_builder.DockerBuilder"

QUIC = {"name": "quic", "version": "rfc9000"}
CLIENT = {**QUIC, "role": "client", "target": "server"}
SERVICES = {
    "server": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {**QUIC, "role": "server"},
    },
    "client": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": CLIENT,
    },
    # gdb does not wrap this one; strace and the profilers do.
    "off": {
        "implementation": {
            "name": "picoquic",
            "type": "iut",
            "debug_compatible": False,
        },
        "protocol": {**QUIC, "role": "server"},
    },
    "ivy": {
        "implementation": {"name": "picoquic", "type": "testers"},
        "protocol": CLIENT,
    },
}


class PicoquicLikeService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager."""

    def __init__(self, test_config, service_name):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = service_name
        self.global_config = None
        self.service_config_to_test = test_config.services[service_name]
        self.test_case = SimpleNamespace(test_config=test_config)

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        """Drop the event: these tests read the images only."""


def load_test(tmp_path, execution_environment, without=(), **service_fields):
    """Load one test through the configuration manager, as a run does."""
    services = {
        name: {**fields, **service_fields.get(name, {})}
        for name, fields in SERVICES.items()
        if name not in without
    }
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


@pytest.fixture(scope="module")
def shipped_plugins():
    """Return the shipped plugins' metadata, by name."""
    return PluginDiscovery().discover_plugins()


@pytest.fixture
def plugin_manager(shipped_plugins, tmp_path):
    """A plugin manager with the shipped environments and a small picoquic."""
    folder = tmp_path / "plugin"
    folder.mkdir()
    (folder / "picoquic.py").write_text("")
    (folder / "Dockerfile").write_text("FROM ubuntu:22.04\n")
    plugins = {
        **shipped_plugins,
        "picoquic": SimpleNamespace(path=str(folder / "picoquic.py")),
    }
    return SimpleNamespace(get_plugin=plugins.get, experiment_context=None)


@pytest.fixture
def builder(mock_docker_client, home):
    """The real DockerBuilder, without buildx, over a daemon with no image."""
    no_buildx = subprocess.CompletedProcess([], 1, "", "buildx: not found")
    mock_docker_client.images.get.side_effect = docker.errors.ImageNotFound("absent")
    DockerBuilder.reset_singleton()
    with patch(SUBPROCESS_RUN, return_value=no_buildx):
        with patch(DOCKER_MODULE) as docker_module:
            docker_module.from_env.return_value = mock_docker_client
            docker_module.errors = docker.errors
            real = DockerBuilder(build_log_file=False)
        docker_class = MagicMock(name="DockerBuilder", return_value=real)
        docker_class.get_instance.return_value = real
        docker_class.was_built_this_session.return_value = False
        with patch(MIXIN_BUILDER, docker_class), patch(LAZY_BUILDER, docker_class):
            yield real


def tag_of(builder, impl_name, version, runtime_mode):
    """Return the tag of an image of this mode, on the builder's platform."""
    return builder.generate_image_tag(
        impl_name=impl_name,
        version=version,
        tag_version="latest",
        runtime_mode=runtime_mode,
        target_platform=builder.get_target_platform(),
    )


def assert_builds(builder, service, plugin_manager, runtime_mode):
    """Prepare the service; check the mode of the two images Docker builds."""
    service.prepare(plugin_manager)

    base, image = [call.kwargs for call in builder.client.images.build.call_args_list]
    assert service.runtime_mode == runtime_mode
    assert image["buildargs"]["RUNTIME_MODE"] == runtime_mode
    assert image["tag"] == tag_of(builder, "picoquic", "rfc9000", runtime_mode)
    assert service.docker_image_tag == image["tag"]
    # The base built is the one the service's build starts from.
    assert base["buildargs"]["RUNTIME_MODE"] == runtime_mode
    assert base["tag"] == image["buildargs"]["BASE_IMAGE"]
    assert base["tag"] == tag_of(builder, "panther_base_service", "", runtime_mode)


ONCE = {"type": "iterations", "iterations": 1}
THRICE = {"type": "iterations", "iterations": 3}
GDB = {"type": "gdb"}
STRACE = {"type": "strace"}
CPU = {"type": "gperf_cpu"}
HEAP = {"type": "gperf_heap"}
MEMCHECK = {"type": "memcheck"}
# (id, execution environments, the mode each of the test's services needs)
CASES = [
    (
        "no-environment",
        [],
        {
            "server": "minimal",
            "client": "minimal",
            "off": "minimal",
            "ivy": "minimal",
        },
    ),
    (
        "iterations-once-then-gdb",
        [ONCE, GDB],
        {"server": "debug", "client": "debug", "off": "minimal", "ivy": "minimal"},
    ),
    (
        # iterations loops every service, so gdb must wrap each of them.
        "iterations-then-gdb",
        [THRICE, {**GDB, "services": ["server", "client", "ivy"]}],
        {"server": "debug", "client": "debug", "ivy": "debug"},
    ),
    (
        "gdb-then-iterations",
        [GDB, THRICE],
        {"server": "debug", "client": "debug", "off": "minimal", "ivy": "minimal"},
    ),
    (
        "strace-then-profiler",
        [STRACE, CPU],
        {
            "server": "profile",
            "client": "profile",
            "off": "profile",
            "ivy": "minimal",
        },
    ),
    (
        "profiler-then-strace",
        [CPU, STRACE],
        {
            "server": "profile",
            "client": "profile",
            "off": "profile",
            "ivy": "minimal",
        },
    ),
    (
        "gdb",
        [GDB],
        {"server": "debug", "client": "debug", "off": "minimal", "ivy": "minimal"},
    ),
    (
        "gdb-on-the-client",
        [{**GDB, "services": ["client"]}],
        {
            "server": "minimal",
            "client": "debug",
            "off": "minimal",
            "ivy": "minimal",
        },
    ),
    (
        "gdb-on-the-tester",
        [{**GDB, "services": ["ivy"]}],
        {
            "server": "minimal",
            "client": "minimal",
            "off": "minimal",
            "ivy": "debug",
        },
    ),
    (
        "each-service-its-own",
        [{**HEAP, "services": ["server"]}, MEMCHECK],
        {"server": "profile", "client": "debug", "off": "debug", "ivy": "minimal"},
    ),
]
ROWS = [
    pytest.param(environments, list(modes), name, mode, id=f"{case}-{name}")
    for case, environments, modes in CASES
    for name, mode in modes.items()
]


@pytest.mark.parametrize("environments, names, service_name, runtime_mode", ROWS)
def test_a_service_gets_the_largest_mode_among_the_environments_that_wrap_it(
    environments, names, service_name, runtime_mode, builder, plugin_manager, tmp_path
):
    left_out = [name for name in SERVICES if name not in names]
    test_config = load_test(tmp_path, environments, without=left_out)

    assert_builds(
        builder,
        PicoquicLikeService(test_config, service_name),
        plugin_manager,
        runtime_mode,
    )


@pytest.mark.parametrize(
    "environments, service_name, own_mode",
    [
        ([], "server", "debug"),
        ([GDB], "server", "minimal"),
        ([GDB], "server", "profile"),
        ([GDB], "ivy", "debug"),
    ],
    ids=[
        "larger-than-none",
        "smaller-than-gdbs",
        "larger-than-gdbs",
        "unwrapped-tester",
    ],
)
def test_a_services_own_runtime_mode_decides_its_image_and_its_base(
    environments, service_name, own_mode, builder, plugin_manager, tmp_path
):
    own = {service_name: {"runtime_mode": own_mode}}
    test_config = load_test(tmp_path, environments, **own)

    assert_builds(
        builder,
        PicoquicLikeService(test_config, service_name),
        plugin_manager,
        own_mode,
    )


def test_a_prebuilt_tester_no_tool_wraps_is_looked_up_under_the_minimal_tag(
    builder, plugin_manager, tmp_path
):
    minimal = tag_of(builder, "picoquic", "rfc9000", "minimal")

    def get(tag):
        if tag == minimal:
            return MagicMock(id="sha256:present")
        raise docker.errors.ImageNotFound(tag)

    builder.client.images.get.side_effect = get
    test_config = load_test(tmp_path, [GDB], ivy={"build_from_source": False})
    service = PicoquicLikeService(test_config, "ivy")

    service.prepare(plugin_manager)

    builder.client.images.build.assert_not_called()
    assert service.docker_image_tag == minimal
    assert service.runtime_mode == "minimal"


@pytest.mark.parametrize("fault", [None, RuntimeError("no plugin list")])
def test_an_environment_whose_plugin_is_not_read_leaves_the_image_minimal(
    fault, builder, plugin_manager, tmp_path
):
    found = plugin_manager.get_plugin

    def get_plugin(name):
        if name != "gdb":
            return found(name)
        if fault is not None:
            raise fault
        return None

    plugin_manager.get_plugin = get_plugin
    service = PicoquicLikeService(load_test(tmp_path, [GDB]), "server")

    assert_builds(builder, service, plugin_manager, "minimal")


def test_the_test_config_lists_each_environment_that_wraps_a_service(tmp_path):
    test_config = load_test(tmp_path, [ONCE, STRACE, {**CPU, "services": ["ivy"]}, GDB])

    wrapping = {
        name: [entry.type for entry in test_config.environments_wrapping(name)]
        for name in SERVICES
    }

    assert wrapping == {
        "server": ["strace", "gdb"],
        "client": ["strace", "gdb"],
        "off": ["strace"],
        "ivy": ["gperf_cpu"],
    }
    # The last of them is the one whose wrapper runs.
    for name in SERVICES:
        running = test_config.environments_wrapping(name)[-1]
        assert test_config.environment_wrapping(name) is running


def test_a_type_repeated_in_place_is_listed_as_its_first_entry(tmp_path):
    test_config = load_test(tmp_path, [STRACE])
    first = test_config.execution_environment[0]
    # Loading refuses a repeated type; a list changed in place is not checked.
    second = first.model_copy(update={"services": ["server"]})
    test_config.execution_environment.append(second)

    wrapping = test_config.environments_wrapping("server")

    assert len(wrapping) == 2
    assert all(entry is first for entry in wrapping)


def test_a_service_nothing_wraps_has_no_wrapping_environment(tmp_path):
    test_config = load_test(tmp_path, [ONCE, GDB])

    assert test_config.environments_wrapping("ivy") == []
    assert test_config.environment_wrapping("ivy") is None

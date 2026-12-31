"""A service of a protocol with no default version runs no version unannounced.

No plugin registers a protocol whose name is misspelt, and nobody has to
register one's own, so there is no default version to take when the service
names none. Such a service runs its plugin's only version file, which one INFO
line names, or is refused with the versions it can name and the protocols that
do have a default. It does not take the plugin's first file by name, which for
ping_pong is a version made to fail. A version: block of the service's own picks
no version file, and no image, so it does not stand for protocol.version.

The plugins here make a start command for a protocol of any name. One that cannot
is refused for the protocol's name alone.
"""

import importlib.util
import logging
import sys
from pathlib import Path

import pytest
import yaml

import panther
from panther.config import ConfigurationManager
from panther.config.core.components.builders import ServiceBuilder
from panther.config.core.components.validators import validate_config_dict
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.core import plugin_decorators
from panther.plugins.core.plugin_config_resolver import PluginConfigResolver
from panther.plugins.plugin_manager import PluginManager

SERVICES = Path(panther.__file__).resolve().parent / "plugins" / "services"
needs_ivy_tester = pytest.mark.skipif(
    not (SERVICES / "testers" / "panther_ivy" / "config_schema.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)
BUILDS = pytest.mark.parametrize("build", ["build", "build_with_port_registry"])
MISSING = object()

# Shipped plugins that do not have just one version file, and what a refusal
# says of their files and versions
SEVERAL_FILES = [
    pytest.param(
        "ping_pong",
        "iut",
        "has several version files",
        "available versions: fail, flaky, functional, random, vulnerable",
        id="ping_pong",
    ),
    pytest.param(
        "panther_ivy",
        "testers",
        "has no version file for it",
        "it has version files for bgp, minip, quic only",
        id="ivy",
        marks=needs_ivy_tester,
    ),
]

# A plugin of the tests' own, whose version files each test writes
STAND_IN = """
from typing import ClassVar, Optional, Tuple

from pydantic import Field

from panther.config.core.models.service import ServiceConfig, VersionBase


class StandInConfig(ServiceConfig):
    VERSION_CLASS: ClassVar[Optional[type]] = VersionBase
    UNBUILDABLE_VERSIONS: ClassVar[Tuple[str, ...]] = ()
    version: VersionBase = Field(
        default_factory=lambda: VersionBase(version="first", commit="", dependencies=[])
    )
"""


class Recorder(logging.Handler):
    """Keep the level and the message of every record at INFO or above."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state, and every Docker socket, out of reach."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")


@pytest.fixture(autouse=True)
def registered_plugins():
    """Fill the plugin and protocol registries, and share no manager."""
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    ConfigurationManager()
    yield
    EventManager.reset_instance()
    PluginManager.reset_singleton()


@pytest.fixture
def logged():
    """Record the service builder's lines at INFO and above."""
    logger = ServiceBuilder().logger
    recorder = Recorder()
    level = logger.level
    logger.addHandler(recorder)
    logger.setLevel(logging.INFO)
    yield recorder.lines
    logger.setLevel(level)
    logger.removeHandler(recorder)


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """Return a function that installs a plugin with the version files named."""

    def install(*files, unbuildable=()):
        folder = tmp_path / "stand_in"
        for file in files:
            path = folder / "version_configs" / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"commit: of-{path.stem}\ndependencies: []\n")
        module_path = folder / "config_schema.py"
        module_path.write_text(STAND_IN)
        spec = importlib.util.spec_from_file_location("stand_in_schema", module_path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        module.StandInConfig.UNBUILDABLE_VERSIONS = unbuildable
        monkeypatch.setattr(
            PluginConfigResolver,
            "resolve_service_config_class",
            lambda *args: module.StandInConfig,
        )

    return install


@pytest.fixture
def registered(monkeypatch):
    """Return a function that replaces the registered protocols by those given."""

    def replace(*protocols):
        plugins = {
            f"client_server:{protocol['name']}": (object, protocol)
            for protocol in protocols
        }
        monkeypatch.setattr(plugin_decorators, "get_protocol_plugins", plugins.copy)

    return replace


def service(name="ping_pong", kind="iut", protocol="quik", version=MISSING):
    """Return a server's configuration, as a parsed YAML service."""
    config = {
        "name": "server",
        "implementation": {"name": name, "type": kind},
        "protocol": {"name": protocol, "role": "server"},
    }
    if version is not MISSING:
        config["protocol"]["version"] = version
    return config


def refusal(
    name,
    versions,
    protocol="quik",
    having="bgp, minip, quic",
    block="",
    files="has several version files",
):
    """Return the text that refuses a service of a protocol with no default."""
    advice = "correct the protocol's name"
    if versions.startswith("available"):
        advice += " or set protocol.version"
    return (
        f"no protocol.version is set{block}, protocol {protocol!r} has no default "
        f"version (the registered protocols that have one are {having}), and {name} "
        f"{files}; {advice}; {versions}"
    )


def experiment(**services):
    """Return a parsed experiment with one test of these services."""
    for config in services.values():
        del config["name"]
    return {
        "tests": [
            {
                "name": "t",
                "network_environment": {"type": "docker_compose"},
                "services": services,
                "steps": {"wait": 500},
            }
        ]
    }


@BUILDS
@pytest.mark.parametrize("version", [MISSING, None, ""], ids=["missing", "null", "''"])
@pytest.mark.parametrize("protocol", ["quik", "http"])
@pytest.mark.parametrize(("name", "kind", "files", "versions"), SEVERAL_FILES)
def test_a_plugin_with_several_version_files_is_refused(
    logged, name, kind, files, versions, protocol, version, build
):
    with pytest.raises(ValueError) as refused:
        getattr(ServiceBuilder(), build)(service(name, kind, protocol, version))

    assert str(refused.value) == refusal(name, versions, protocol, files=files)
    assert logged == []


@BUILDS
@pytest.mark.parametrize("version", [MISSING, "rfc9000"], ids=["no-block", "block"])
def test_several_files_of_which_one_can_be_built_are_refused_too(
    logged, stand_in, version, build
):
    stand_in("draft29.yaml", "rfc9000.yaml", unbuildable=("draft29",))
    written = service("stand_in")
    block = ""
    if version is not MISSING:
        written["version"] = {"version": version}
        block = " (the 'rfc9000' of the version: block does not count)"

    with pytest.raises(ValueError) as refused:
        getattr(ServiceBuilder(), build)(written)

    assert str(refused.value) == refusal(
        "stand_in",
        "available versions: rfc9000",
        block=block,
        files="has several version files, not all of which can be built",
    )
    assert logged == []


def test_a_run_is_refused_at_its_load_and_names_each_service(tmp_path):
    path = tmp_path / "experiment.yaml"
    path.write_text(
        yaml.safe_dump(experiment(one=service(), two=service())),
        encoding="utf-8",
    )

    with pytest.raises(Exception) as refused:
        ConfigurationManager().load_full_config(str(path))

    text = str(refused.value)
    assert "service 'one': no protocol.version is set, protocol 'quik' has no" in text
    assert "service 'two': no protocol.version is set, protocol 'quik' has no" in text


def test_the_web_forms_check_refuses_it_too():
    result = validate_config_dict(experiment(one=service(), two=service()))

    first, second = [error.message for error in result.errors]
    assert "service 'one': no protocol.version is set, protocol 'quik' has no" in first
    assert "service 'two': no protocol.version is set, protocol 'quik' has no" in second


@BUILDS
def test_a_plugins_only_version_file_is_taken_and_named(logged, build):
    config = getattr(ServiceBuilder(), build)(service("frr_bgp"))

    assert config.protocol.version == "rfc4271"
    assert logged == [
        (
            "INFO",
            "Service 'server' names no protocol.version: frr_bgp runs rfc4271, its "
            "only version file",
        )
    ]


def test_the_only_file_in_the_protocols_own_folder_is_taken(stand_in):
    stand_in("quik/draft1.yaml", "quic/draft29.yaml", "quic/rfc9000.yaml")

    config = ServiceBuilder().build(service("stand_in"))

    assert config.protocol.version == "draft1"


@pytest.mark.parametrize("file", ["draft1.yaml", "quik/draft1.yaml"])
def test_an_only_version_file_that_cannot_be_built_is_not_taken(stand_in, file):
    stand_in(file, unbuildable=("draft1",))

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service("stand_in"))

    assert str(refused.value) == refusal(
        "stand_in",
        "none of its version files can be built",
        files="has just one version file, which cannot be built",
    )


@pytest.mark.parametrize("version", [MISSING, "draft1", "zz"])
@pytest.mark.parametrize("file", ["draft1.yaml", "quic/draft1.yaml"])
def test_a_registered_protocols_refusal_says_that_no_file_can_be_built(
    stand_in, file, version
):
    stand_in(file, unbuildable=("draft1",))

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service("stand_in", protocol="quic", version=version))

    assert str(refused.value).endswith("; none of its version files can be built")


@BUILDS
@pytest.mark.parametrize(("name", "kind", "files", "versions"), SEVERAL_FILES)
def test_a_version_named_in_a_version_block_does_not_count(
    logged, name, kind, files, versions, build
):
    written = {**service(name, kind), "version": {"version": "rfc9000"}}

    with pytest.raises(ValueError) as refused:
        getattr(ServiceBuilder(), build)(written)

    block = " (the 'rfc9000' of the version: block does not count)"
    assert str(refused.value) == refusal(name, versions, block=block, files=files)
    assert logged == []


@pytest.mark.parametrize("block", [{}, None, {"server": {"network": {"port": 1}}}])
def test_a_version_block_that_names_no_version_is_not_spoken_of(block):
    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build({**service("ping_pong"), "version": block})

    assert str(refused.value) == refusal(
        "ping_pong", "available versions: fail, flaky, functional, random, vulnerable"
    )


def test_protocol_version_beside_a_version_block_is_what_runs():
    written = {**service(version="random"), "version": {"version": "random"}}

    assert ServiceBuilder().build(written).version.version == "random"


def test_a_version_block_is_merged_over_the_only_file(logged):
    written = {**service("frr_bgp"), "version": {"server": {"binary": {"dir": "/d"}}}}

    config = ServiceBuilder().build(written)

    assert config.version.version == config.protocol.version == "rfc4271"
    assert config.version.server["binary"] == {"dir": "/d", "name": "bgpd"}
    assert [level for level, _ in logged] == ["INFO"]


def test_a_version_config_alone_is_no_way_round():
    written = service()
    written["implementation"]["version_config"] = {"server": {"network": {"port": 1}}}

    with pytest.raises(ValueError, match="protocol 'quik' has no default version"):
        ServiceBuilder().build(written)


def test_a_block_does_not_replace_a_default_the_plugin_lacks():
    written = {**service(protocol="bgp"), "version": {"version": "mine"}}

    with pytest.raises(ValueError, match="no version file for rfc4271"):
        ServiceBuilder().build(written)


@pytest.mark.parametrize("version", ["fail", "random"])
def test_a_version_the_service_names_is_kept(logged, version):
    config = ServiceBuilder().build(service(version=version))

    assert config.protocol.version == version
    assert config.version.version == version
    assert logged == []


def test_before_plugin_discovery_no_service_is_refused(registered, logged):
    registered()

    config = ServiceBuilder().build(service("picoquic", protocol="quic"))

    assert config.protocol.version is None
    assert logged == []


@pytest.mark.parametrize("name", ["picoquic", "quiche"])
@pytest.mark.parametrize(
    ("protocol", "error"),
    [
        (None, "Missing protocol configuration"),
        ({"role": "server"}, "Protocol missing name"),
    ],
    ids=["no-protocol", "no-name"],
)
def test_a_protocol_with_no_name_is_refused_for_that_alone(
    logged, name, protocol, error
):
    written = service(name)
    del written["protocol"]
    if protocol is not None:
        written["protocol"] = protocol
    builder = ServiceBuilder()

    builder.build(written)

    assert builder.context.errors == [error]
    assert logged == []


@pytest.mark.parametrize("written", ["CoAP", "coap"])
def test_a_registered_name_with_capitals_gives_its_default(
    stand_in, registered, written
):
    stand_in("draft1.yaml", "rfc7252.yaml")
    registered({"name": "CoAP", "default_version": "rfc7252"})

    config = ServiceBuilder().build(service("stand_in", protocol=written))

    assert config.protocol.version == "rfc7252"


def test_the_first_of_two_protocols_of_one_name_gives_the_default(stand_in, registered):
    stand_in("draft1.yaml", "rfc7252.yaml")
    registered(
        {"name": "coap", "default_version": "rfc7252"},
        {"name": "CoAP", "default_version": "draft1"},
    )

    config = ServiceBuilder().build(service("stand_in", protocol="coap"))

    assert config.protocol.version == "rfc7252"


def test_a_registered_name_that_is_not_text_is_passed_over(registered):
    registered(
        {"name": 7, "default_version": "seven"},
        {"name": "quic", "default_version": "rfc9000"},
    )

    config = ServiceBuilder().build(service("picoquic", protocol="quic"))

    assert config.protocol.version == "rfc9000"


def test_a_registered_protocol_that_declares_no_default_is_refused_alike(
    stand_in, registered
):
    stand_in("draft1.yaml", "draft2.yaml")
    registered(
        {"name": "coap", "default_version": None},
        {"name": "quic", "default_version": "rfc9000"},
    )

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service("stand_in", protocol="coap"))

    assert str(refused.value) == refusal(
        "stand_in", "available versions: draft1, draft2", "coap", "quic"
    )

"""A service without protocol.version runs the default version of its protocol.

The service builder writes the version its protocol declares as default into
the service's protocol, whether protocol.version is missing, null or empty, and
one INFO line names it. The version file of that name then gives the service's
version, its run command and its image, for an implementation under test and
for the Ivy tester alike.

The second half reads what a service writes itself: its version: block and,
below it, an implementation.version_config that names no other version. Both are
merged over the version file, into implementation.version_config, which the
plugin factory keeps, so a saved configuration runs again as it ran, and into
the service's version, for a plugin with a typed version or a block. A
version_config that names another version, or none beside a named one, is
replaced with a warning. The version's name, the commit and the
dependencies stay the file's, since the image is built from them, and a warning
names each that the service sets to another value.
"""

import copy
import importlib.util
import logging
import sys
from pathlib import Path
from types import MappingProxyType
from unittest.mock import MagicMock

import pytest
import yaml
from omegaconf import OmegaConf

import panther
from panther.config import ConfigurationManager
from panther.config.core.components.builders import ServiceBuilder
from panther.config.core.components.validators import validate_config_dict
from panther.config.core.models.service import ProtocolConfig
from panther.core.docker_builder.plugin_mixin import service_manager_docker_mixin
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.core import plugin_decorators
from panther.plugins.core.plugin_config_resolver import PluginConfigResolver
from panther.plugins.core.plugin_decorators import (
    get_protocol_by_name,
    get_version_config,
)
from panther.plugins.core.plugin_factory import PluginFactory
from panther.plugins.plugin_manager import PluginManager

SERVICES = Path(panther.__file__).resolve().parent / "plugins" / "services"
IVY_TESTER = SERVICES / "testers" / "panther_ivy"
needs_ivy_tester = pytest.mark.skipif(
    not (IVY_TESTER / "config_schema.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)

# Each kind of plugin: typed version, none, and a folder of files per protocol.
SERVICES_WITHOUT_A_VERSION = [
    pytest.param("picoquic", "iut", "quic", "rfc9000", id="picoquic"),
    pytest.param("aioquic", "iut", "quic", "rfc9000", id="aioquic"),
    pytest.param("lsquic", "iut", "quic", "rfc9000", id="lsquic"),
    pytest.param("frr_bgp", "iut", "bgp", "rfc4271", id="frr_bgp"),
    pytest.param("ping_pong", "iut", "minip", "functional", id="ping_pong"),
    pytest.param("picoquic", "IUT", "QUIC", "rfc9000", id="upper-case-names"),
    *(
        pytest.param(
            "panther_ivy",
            "testers",
            protocol,
            version,
            id=f"ivy-{protocol}",
            marks=needs_ivy_tester,
        )
        for protocol, version in (
            ("quic", "rfc9000"),
            ("bgp", "rfc4271"),
            ("minip", "functional"),
        )
    ),
]
BUILDS = pytest.mark.parametrize("build", ["build", "build_with_port_registry"])
MISSING = object()

# A plugin of the tests' own, which no registry knows: with a typed version and
# without one. The typed one keeps the arguments its version is asked with.
STAND_IN = """
from typing import ClassVar, Optional

from pydantic import Field

from panther.config.core.models.service import ServiceConfig, VersionBase


class PlainConfig(ServiceConfig):
    pass


class TypedVersion(VersionBase):
    server: Optional[dict] = Field(default_factory=dict)


class TypedConfig(ServiceConfig):
    VERSION_CLASS: ClassVar[Optional[type]] = TypedVersion
    asked: ClassVar[list] = []
    version: TypedVersion = Field(default_factory=TypedVersion)

    @classmethod
    def load_version(cls, *args, **kwargs):
        cls.asked.append((args, kwargs))
        return super().load_version(*args, **kwargs)
"""
FILE = """\
version: rfc9000
commit: abc
server:
  network: {port: 1, interface: eth0}
  binary: {name: program}
"""


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


class Recorder(logging.Handler):
    """Keep the level and the message of every record at INFO or above."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))

    def of(self, level):
        """Return the messages recorded at a level."""
        return [message for name, message in self.lines if name == level]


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
    yield recorder
    logger.setLevel(level)
    logger.removeHandler(recorder)


@pytest.fixture
def factory_logged():
    """Record the plugin factory's lines about version configurations."""
    logger = logging.getLogger(f"{PluginFactory.__module__}.PluginFactory")
    recorder = Recorder()
    recorder.addFilter(lambda record: "version config" in record.getMessage().lower())
    level = logger.level
    logger.addHandler(recorder)
    logger.setLevel(logging.INFO)
    yield recorder
    logger.setLevel(level)
    logger.removeHandler(recorder)


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """Return a function that installs the stand-in plugin with one version file.

    A text of None leaves the file out.
    """

    def install(typed, text=FILE):
        folder = tmp_path / "stand_in"
        folder.joinpath("version_configs").mkdir(parents=True)
        if text is not None:
            folder.joinpath("version_configs", "rfc9000.yaml").write_text(text)
        path = folder / "config_schema.py"
        path.write_text(STAND_IN)
        spec = importlib.util.spec_from_file_location("stand_in_config_schema", path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        config_class = module.TypedConfig if typed else module.PlainConfig
        monkeypatch.setattr(
            PluginConfigResolver,
            "resolve_service_config_class",
            lambda *args: config_class,
        )
        return config_class

    return install


def service(name="picoquic", kind="iut", protocol="quic", version=MISSING, own=MISSING):
    """Return a server's configuration.

    Args:
        name: The implementation's name.
        kind: The implementation's type.
        protocol: The protocol's name.
        version: protocol.version, left out by default.
        own: implementation.version_config, left out by default.

    Returns:
        The configuration, as a parsed YAML service.
    """
    config = {
        "name": "server",
        "implementation": {"name": name, "type": kind},
        "protocol": {"name": protocol, "role": "server"},
    }
    if version is not MISSING:
        config["protocol"]["version"] = version
    if own is not MISSING:
        config["implementation"]["version_config"] = own
    return config


def version_file(name, version="rfc9000"):
    """Return what a QUIC implementation's version file holds."""
    path = SERVICES / "iut" / "quic" / name / "version_configs" / f"{version}.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def version_of(config):
    """Return a service's version as a dict, typed or not."""
    version = config.version
    return version if isinstance(version, dict) else version.model_dump()


def experiment_text(services, output_dir):
    """Return the YAML of an experiment with one test."""
    return yaml.safe_dump(
        {
            "logging": {"level": "INFO"},
            "paths": {"output_dir": str(output_dir)},
            "tests": [
                {
                    "name": "t",
                    "network_environment": {"type": "docker_compose"},
                    "services": services,
                    "steps": {"wait": 500},
                }
            ],
        }
    )


def load(tmp_path, text):
    """Load an experiment from its YAML text, as panther run does."""
    config = tmp_path / "experiment.yaml"
    config.write_text(text, encoding="utf-8")
    return ConfigurationManager().load_full_config(str(config))


def managers_of(tmp_path, global_config, experiment):
    """Return the managers setup_services builds for the one test, by name."""
    [test] = experiment.tests
    events = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("service-without-a-version-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = events
    host.emitter_registry = EmitterRegistry(events)
    host.plugin_manager = PluginManager(
        plugin_directories=None, event_manager=events, global_config=global_config
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    return {manager.service_name: manager for manager in host.service_managers}


@pytest.mark.parametrize(
    ("name", "default"),
    [("quic", "rfc9000"), ("bgp", "rfc4271"), ("minip", "functional")],
)
def test_each_protocol_declares_a_default_version(name, default):
    protocol = get_protocol_by_name(name)

    assert protocol["default_version"] == default
    assert protocol["default_version"] in protocol["versions"]


@BUILDS
@pytest.mark.parametrize("version", [MISSING, None, ""], ids=["missing", "null", "''"])
@pytest.mark.parametrize(
    ("name", "kind", "protocol", "default"), SERVICES_WITHOUT_A_VERSION
)
def test_the_protocols_default_is_the_services_version(
    logged, name, kind, protocol, default, version, build
):
    written = service(name, kind, protocol, version)
    parts = dict(written)
    before = copy.deepcopy(parts)

    config = getattr(ServiceBuilder(), build)(written)

    assert config.protocol.version == default
    if type(config).VERSION_CLASS is not None:
        assert config.version.version == default
    assert logged.lines == [
        (
            "INFO",
            f"Service 'server' names no protocol.version: {name} runs {default}, "
            f"the default version of protocol {protocol.lower()}",
        )
    ]
    assert parts == before


@pytest.mark.parametrize(
    ("typed", "text"),
    [(True, "server: ["), (False, "server: ["), (False, "- server")],
    ids=["typed", "plain", "plain-list"],
)
def test_a_default_version_that_cannot_be_read_is_not_announced(
    logged, stand_in, typed, text
):
    stand_in(typed, text)
    builder = ServiceBuilder()

    config = builder.build(service("stand_in"))

    assert config.protocol.version == "rfc9000"
    [(level, message)] = logged.lines
    assert level == "WARNING"
    assert message.startswith("Could not load version for stand_in: ")
    assert builder.context.warnings == [message]


@pytest.mark.parametrize("version", [MISSING, "rfc9000"], ids=["unnamed", "named"])
def test_a_typed_version_is_asked_for_by_its_name_and_its_protocols(stand_in, version):
    # No shipped plugin's protocols share a version name, so none shows it
    config_class = stand_in(typed=True)

    ServiceBuilder().build(service("stand_in", version=version))

    assert config_class.asked == [
        ((), {"protocol_version_override": "rfc9000", "protocol_name": "quic"})
    ]


@pytest.mark.parametrize("gives", ["made", None])
def test_a_typed_class_can_load_a_version_that_no_file_provides(
    monkeypatch, stand_in, gives
):
    config_class = stand_in(typed=True, text=None)
    version_class = config_class.VERSION_CLASS
    loaded = version_class(version=gives) if gives else None
    monkeypatch.setattr(config_class, "load_version", lambda **asked: loaded)

    config = ServiceBuilder().build(service("stand_in", version="rfc9000"))

    assert config.version == (loaded or version_class())


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "plain"])
def test_a_version_file_that_does_not_name_itself_has_its_files_name(stand_in, typed):
    # The plugin factory keeps a version_config by that name
    stand_in(typed, text="server: {yy: 1}")
    written = {**service("stand_in"), "version": {"server": {"zz": 1}}}

    config = ServiceBuilder().build(written)

    assert config.implementation.version_config == {
        "version": "rfc9000",
        "server": {"yy": 1, "zz": 1},
    }


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "plain"])
def test_a_version_that_only_a_yml_file_provides_is_refused(tmp_path, stand_in, typed):
    stand_in(typed)
    (tmp_path / "stand_in/version_configs/draft29.yml").write_text(FILE)

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service("stand_in", version="draft29"))

    assert str(refused.value) == (
        "protocol.version 'draft29': stand_in has no version file of that name for "
        "protocol quic; available versions: rfc9000"
    )


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "plain"])
def test_a_file_for_every_protocol_wins_over_the_protocols_own(
    tmp_path, stand_in, typed
):
    stand_in(typed)
    folder = tmp_path / "stand_in/version_configs/quic"
    folder.mkdir()
    (folder / "rfc9000.yaml").write_text("commit: folder\nserver: {zz: folder}\n")
    written = service("stand_in", version="rfc9000", own={"version": "rfc9000"})

    config = ServiceBuilder().build(written)

    assert config.implementation.version_config == yaml.safe_load(FILE)


@BUILDS
@pytest.mark.parametrize("own_version", [None, "rfc9000"])
def test_the_version_of_a_protocol_under_the_implementation_is_the_one_that_runs(
    logged, own_version, build
):
    written = service(version=own_version)
    written["implementation"]["protocol"] = {
        "name": "quic",
        "role": "server",
        "version": "draft29",
    }

    config = getattr(ServiceBuilder(), build)(written)

    assert config.protocol.version == "draft29"
    assert config.version.version == "draft29"
    assert logged.lines == []


@BUILDS
def test_a_protocol_under_the_implementation_takes_its_own_default(logged, build):
    written = service("ping_pong", protocol="quic", version="rfc9000")
    written["implementation"]["protocol"] = {"name": "minip", "role": "server"}

    config = getattr(ServiceBuilder(), build)(written)

    assert config.protocol.version == "functional"
    assert config.version.version == "functional"
    assert len(logged.of("INFO")) == 1


@pytest.mark.parametrize("name", ["picoquic", "aioquic"])
def test_a_named_version_is_kept_and_not_announced(logged, name):
    config = ServiceBuilder().build(service(name, version="rfc9000"))

    assert config.protocol.version == "rfc9000"
    assert logged.lines == []


@pytest.mark.parametrize(
    "wrap",
    [MappingProxyType, lambda data: ProtocolConfig(**data)],
    ids=["read-only-mapping", "protocol-config"],
)
def test_a_protocol_that_is_not_a_dict_takes_the_default_too(wrap):
    written = service()
    protocol = written["protocol"] = wrap(written["protocol"])

    config = ServiceBuilder().build(written)

    assert config.protocol.version == "rfc9000"
    assert config.version.version == "rfc9000"
    assert dict(protocol).get("version") is None


def test_the_version_of_a_protocol_that_is_not_a_dict_is_loaded():
    written = service(version="draft29")
    written["protocol"] = MappingProxyType(written["protocol"])

    assert ServiceBuilder().build(written).version.version == "draft29"


def test_a_plugins_only_version_file_serves_a_protocol_whose_default_it_lacks(logged):
    config = ServiceBuilder().build(service("frr_bgp", protocol="quic"))

    assert config.protocol.version == "rfc4271"
    assert logged.lines == [
        (
            "INFO",
            "Service 'server' names no protocol.version: frr_bgp runs rfc4271, its "
            "only version file",
        )
    ]


def test_a_plugin_with_several_files_and_none_for_the_default_is_refused():
    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service("ping_pong", protocol="bgp"))

    assert str(refused.value) == (
        "no protocol.version is set, and ping_pong has no version file for rfc4271, "
        "the default version of protocol bgp; available versions: fail, flaky, "
        "functional, random, vulnerable"
    )


def test_a_plugin_with_several_files_is_refused_although_one_can_be_built(
    tmp_path, stand_in
):
    config_class = stand_in(typed=True)
    config_class.UNBUILDABLE_VERSIONS = ("draft29",)
    folder = tmp_path / "stand_in" / "version_configs"
    folder.joinpath("draft29.yaml").write_text(FILE)

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service("stand_in", protocol="minip"))

    assert str(refused.value) == (
        "no protocol.version is set, and stand_in has no version file for functional, "
        "the default version of protocol minip; available versions: rfc9000"
    )


@pytest.mark.parametrize("version", [MISSING, "rfc9000"], ids=["unnamed", "named"])
def test_the_web_forms_check_takes_the_default_too(logged, version):
    written = service(version=version)
    del written["name"]

    client = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {
            "name": "quic",
            "role": "client",
            "version": "rfc9000",
            "target": "srv",
        },
    }

    result = validate_config_dict(
        {
            "tests": [
                {
                    "name": "t",
                    "network_environment": {"type": "docker_compose"},
                    "services": {"srv": written, "cli": client},
                    "steps": {"wait": 5},
                }
            ]
        }
    )

    assert result.errors == []
    announced = [
        "Service 'srv' names no protocol.version: picoquic runs rfc9000, the default "
        "version of protocol quic"
    ]
    assert logged.of("INFO") == (announced if version is MISSING else [])


@pytest.mark.parametrize("version", [MISSING, "named"], ids=["unnamed", "named"])
@pytest.mark.parametrize(
    ("name", "kind", "protocol", "default"),
    [
        pytest.param("frr_bgp", "iut", "bgp", "rfc4271", id="frr_bgp"),
        pytest.param("ping_pong", "iut", "minip", "functional", id="ping_pong"),
        *(
            pytest.param(
                "panther_ivy",
                "testers",
                protocol,
                default,
                id=f"ivy-{protocol}",
                marks=needs_ivy_tester,
            )
            for protocol, default in (("quic", "rfc9000"), ("bgp", "rfc4271"))
        ),
    ],
)
def test_an_image_without_a_version_is_built_as_the_protocols_default(
    tmp_path, monkeypatch, name, kind, protocol, default, version
):
    [folder] = SERVICES.glob(f"**/{name}/version_configs")
    [path] = [
        path
        for path in folder.glob(f"**/{default}.yaml")
        if path.parent.name in ("version_configs", protocol)
    ]
    file = yaml.safe_load(path.read_text(encoding="utf-8"))
    written = service(name, kind, protocol, version if version is MISSING else default)
    del written["name"]
    loaded = load(tmp_path, experiment_text({"srv": written}, tmp_path / "outputs"))
    manager = managers_of(tmp_path, *loaded)["srv"]
    builder = MagicMock()
    builder.image_exists.return_value = False
    builder.get_effective_build_platform.return_value = (
        builder.get_target_platform.return_value
    )
    monkeypatch.setattr(
        service_manager_docker_mixin.DockerBuilder,
        "get_instance",
        lambda *args, **kwargs: builder,
    )
    manager._docker_builder = builder

    manager._generate_service_docker_image(MagicMock())

    assert builder.generate_image_tag.call_args.kwargs["version"] == default
    built = builder.build_image.call_args.kwargs["config"]
    assert built["version"] == default
    assert built["commit"] == file.get("commit", "")
    assert built["dependencies"] == file.get("dependencies", [])


@pytest.mark.parametrize("protocol", ["quic", "nosuch"])
def test_a_plugin_without_version_files_keeps_no_version(logged, protocol):
    config = ServiceBuilder().build(service("nosuch", protocol=protocol))

    assert config.protocol.version is None
    assert logged.of("INFO") == []


@needs_ivy_tester
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quic_tester_without_a_version_renders_the_rfc9000_command(tmp_path, role):
    peer = {"server": "client", "client": "server"}[role]
    test = f"quic_{peer}_test_max"

    def command(version):
        protocols = {
            name: {"name": "quic", "role": name, **version} for name in (role, peer)
        }
        protocols["client"]["target"] = "server_service"
        services = {
            f"{role}_service": {
                "implementation": {
                    "name": "panther_ivy",
                    "type": "testers",
                    "test": test,
                },
                "protocol": protocols[role],
                # With the default, 0, each manager picks another seed
                "version": {"parameters": {"seed": 7}},
            },
            f"{peer}_service": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": protocols[peer],
            },
        }
        EventManager.reset_instance()
        PluginManager.reset_singleton()
        loaded = load(tmp_path, experiment_text(services, tmp_path / "outputs"))
        return managers_of(tmp_path, *loaded)[f"{role}_service"].generate_run_command()

    assert command({}) == command({"version": "rfc9000"})


@BUILDS
@pytest.mark.parametrize("version", [MISSING, "rfc9000"], ids=["unnamed", "named"])
@pytest.mark.parametrize("own", [MISSING, None], ids=["no-config", "null-config"])
@pytest.mark.parametrize("name", ["picoquic", "aioquic", "lsquic"])
def test_a_version_block_is_merged_over_the_version_file(
    logged, name, own, version, build
):
    # A saved configuration holds a null version_config
    block = {"server": {"network": {"port": 5555}, "zz": 1}}
    file = version_file(name)
    written = {**service(name, version=version, own=own), "version": block}
    parts = dict(written)
    before = copy.deepcopy(parts)
    builder = ServiceBuilder()

    config = getattr(builder, build)(written)

    for merged in (config.implementation.version_config, version_of(config)):
        assert merged["server"]["network"] == {
            **file["server"]["network"],
            "port": 5555,
        }
        assert merged["server"]["zz"] == 1
        assert merged["server"]["binary"] == file["server"]["binary"]
        assert merged["client"] == file["client"]
        assert merged["commit"] == file["commit"]
        assert merged["version"] == "rfc9000"
    # The typed version has no env, which only the version config carries
    assert config.implementation.version_config.get("env") == file.get("env")
    assert logged.of("WARNING") == []
    assert builder.context.warnings == []
    assert parts == before


@pytest.mark.parametrize("name", ["picoquic", "aioquic", "lsquic"])
@pytest.mark.parametrize("version", [MISSING, "rfc9000"], ids=["unnamed", "named"])
@pytest.mark.parametrize("block", [None, {}], ids=["null", "empty"])
def test_a_block_that_says_nothing_leaves_the_version_file_alone(
    logged, name, version, block
):
    builder = ServiceBuilder()

    config = builder.build({**service(name, version=version), "version": block})

    assert config.protocol.version == "rfc9000"
    assert config.implementation.version_config is None
    assert builder.context.warnings == []
    assert logged.of("WARNING") == []
    if name == "picoquic":
        assert config.version.version == "rfc9000"
    else:
        assert not hasattr(config, "version")


@pytest.mark.parametrize("name", ["picoquic", "aioquic"])
@pytest.mark.parametrize("block", ["draft29", 5, ["a"]], ids=repr)
def test_a_block_that_is_no_mapping_is_not_applied_beside_a_named_version(
    logged, name, block
):
    builder = ServiceBuilder()

    config = builder.build({**service(name, version="rfc9000"), "version": block})

    warning = (
        "Service 'server': its version: is no mapping and is not applied; "
        "protocol.version names the version"
    )
    assert logged.of("WARNING") == [warning]
    assert builder.context.warnings == [warning]
    assert config.protocol.version == "rfc9000"
    if name == "picoquic":
        assert config.version.version == "rfc9000"
    else:
        assert not hasattr(config, "version")


def test_a_block_that_is_no_mapping_does_not_take_the_version_config_away(logged):
    written = service("aioquic", own={"server": {"zz": 2}})
    builder = ServiceBuilder()

    config = builder.build({**written, "version": "draft29"})

    file = version_file("aioquic")
    merged = config.implementation.version_config
    assert merged["server"] == {**file["server"], "zz": 2}
    assert not hasattr(config, "version")
    warning = (
        "Service 'server': its version: is no mapping and is not applied; aioquic "
        "runs rfc9000"
    )
    assert builder.context.warnings == [warning]
    assert logged.of("WARNING") == [warning]


@pytest.mark.parametrize("name", ["aioquic", "lsquic"])
def test_a_block_that_is_no_mapping_is_warned_of_at_the_first_load_only(
    tmp_path, logged, name
):
    written = {**service(name), "version": "draft29"}
    del written["name"]
    text = experiment_text({"srv": written}, tmp_path / "outputs")
    global_config, experiment = load(tmp_path, text)
    assert len(logged.of("WARNING")) == 1
    logged.lines.clear()

    _, again = load(
        tmp_path,
        "\n".join(
            OmegaConf.to_yaml(part.model_dump()) for part in (global_config, experiment)
        ),
    )

    assert [line for line in logged.lines if "ersion" in line[1]] == []
    services = [part.tests[0].services["srv"] for part in (experiment, again)]
    assert services[0].model_dump() == services[1].model_dump()


@pytest.mark.parametrize("name", ["picoquic", "aioquic"])
def test_a_read_only_block_is_merged_at_every_depth(name):
    deep = MappingProxyType({"zz": MappingProxyType({"a": 1})})
    block = MappingProxyType({"server": deep, "own": deep})

    config = ServiceBuilder().build({**service(name), "version": block})

    merged = config.implementation.version_config
    assert merged["server"] == {**version_file(name)["server"], "zz": {"a": 1}}
    assert merged["own"] == {"zz": {"a": 1}}


@pytest.mark.parametrize("version", [MISSING, "rfc9000"], ids=["unnamed", "named"])
@pytest.mark.parametrize("part", ["block", "version_config"])
@pytest.mark.parametrize("name", ["picoquic", "aioquic"])
def test_a_key_left_empty_over_a_section_of_the_file_says_nothing(name, part, version):
    file = version_file(name)
    settings = {
        "client": None,
        "server": {"network": None, "binary": {"name": None}, "zz": 1},
    }
    written = service(name, version=version)
    if part == "block":
        written["version"] = settings
    else:
        settings["version"] = "rfc9000"
        written["implementation"]["version_config"] = settings

    merged = ServiceBuilder().build(written).implementation.version_config

    assert merged["client"] == file["client"]
    assert merged["server"]["network"] == file["server"]["network"]
    # An empty value of a plain setting clears it
    assert merged["server"]["binary"] == {**file["server"]["binary"], "name": None}
    assert merged["server"]["zz"] == 1


@pytest.mark.parametrize("part", ["block", "version_config"])
@pytest.mark.parametrize("name", ["picoquic", "aioquic"])
def test_two_services_that_share_their_settings_do_not_share_the_merged_ones(
    tmp_path, name, part
):
    # safe_dump writes the settings once, and an alias for the second service
    settings = {"server": {"zz": [{"a": 1}]}}
    services = {}
    for role in ("first", "second"):
        services[role] = service(name)
        del services[role]["name"]
        if part == "block":
            services[role]["version"] = settings
        else:
            services[role]["implementation"]["version_config"] = settings
    text = experiment_text(services, tmp_path / "outputs")
    assert "*id001" in text

    built = load(tmp_path, text)[1].tests[0].services

    # A document given to the builder itself keeps its aliases to the end
    pair = [
        ServiceBuilder().build(copy.copy({**services[role], "name": role}))
        for role in ("first", "second")
    ]
    for one, other in (built.values(), pair):
        one.implementation.version_config["server"]["zz"][0]["a"] = 2
        assert other.implementation.version_config["server"]["zz"] == [{"a": 1}]
        if part == "block":
            version_of(one)["server"]["zz"][0]["a"] = 3
            assert version_of(other)["server"]["zz"] == [{"a": 1}]
    assert settings == {"server": {"zz": [{"a": 1}]}}


@needs_ivy_tester
def test_a_testers_block_is_merged_over_its_protocols_file():
    path = IVY_TESTER / "version_configs" / "bgp" / "rfc4271.yaml"
    file = yaml.safe_load(path.read_text(encoding="utf-8"))
    written = service("panther_ivy", "testers", "bgp")

    config = ServiceBuilder().build({**written, "version": {"parameters": {"zz": 1}}})

    assert config.version.version == "rfc4271"
    for merged in (config.implementation.version_config, version_of(config)):
        assert merged["parameters"] == {**(file.get("parameters") or {}), "zz": 1}


@pytest.mark.parametrize("name", ["picoquic", "aioquic"])
def test_the_images_settings_stay_the_files_with_a_warning_for_each_change(
    logged, name
):
    file = version_file(name)
    block = {"version": "mine", "commit": "abc", "dependencies": [{"name": "d"}]}
    builder = ServiceBuilder()

    config = builder.build({**service(name, version="rfc9000"), "version": block})

    warnings = [
        f"Service 'server': the {key} in its version: block is not applied; its "
        f"image takes the {key} of the version file rfc9000.yaml"
        for key in ("version", "commit", "dependencies")
    ]
    assert logged.of("WARNING") == warnings
    assert builder.context.warnings == warnings
    merged = config.implementation.version_config
    assert merged == {**file, "version": "rfc9000"}
    assert version_of(config)["commit"] == file["commit"]


def test_a_block_that_repeats_the_images_settings_is_not_warned_of(logged):
    file = version_file("aioquic")
    # aioquic's file has no dependencies, which null and an empty list both say
    assert "dependencies" not in file
    for dependencies in (None, []):
        block = {
            "version": file["version"],
            "commit": file["commit"],
            "dependencies": dependencies,
        }

        ServiceBuilder().build(
            {**service("aioquic", version="rfc9000"), "version": block}
        )

    assert logged.of("WARNING") == []


@pytest.mark.parametrize(
    ("version", "own", "warned"),
    [
        (MISSING, {"version": "mine", "commit": "abc"}, ("version", "commit")),
        ("rfc9000", {"version": "rfc9000", "commit": "abc"}, ("commit",)),
        ("rfc9000", {"version": "rfc9000", "commit": None}, ("commit",)),
    ],
    ids=["unnamed", "named", "null-commit"],
)
def test_the_images_settings_of_a_version_config_are_warned_of_too(
    logged, version, own, warned
):
    written = service("aioquic", version=version, own={**own, "server": {"zz": 1}})

    config = ServiceBuilder().build(written)

    assert logged.of("WARNING") == [
        f"Service 'server': the {key} in its implementation.version_config is not "
        f"applied; its image takes the {key} of the version file rfc9000.yaml"
        for key in warned
    ]
    merged = config.implementation.version_config
    assert merged["commit"] == version_file("aioquic")["commit"]
    assert merged["version"] == "rfc9000"
    assert merged["server"]["zz"] == 1


@pytest.mark.parametrize("version", [MISSING, "named"], ids=["unnamed", "named"])
@pytest.mark.parametrize("shape", ["block", "version_config", "both"])
def test_a_saved_configuration_loads_again_as_it_ran_without_a_warning(
    tmp_path, logged, version, shape
):
    services = {}
    for name, protocol, default in (
        ("aioquic", "quic", "rfc9000"),
        ("lsquic", "quic", "rfc9000"),
        ("picoquic", "quic", "rfc9000"),
        ("quinn", "quic", "rfc9000"),
        ("ping_pong", "minip", "functional"),
    ):
        named = version is not MISSING
        written = service(
            name, protocol=protocol, version=default if named else MISSING
        )
        del written["name"]
        if shape != "version_config":
            written["version"] = {"server": {"zz": 1, "network": {"port": 5555}}}
        if shape != "block":
            own = {"server": {"zz": 2, "network": {"port": 6666}}}
            if named:
                own["version"] = default
            written["implementation"]["version_config"] = own
        services[f"{name}_server"] = written
    text = experiment_text(services, tmp_path / "outputs")
    global_config, experiment = load(tmp_path, text)
    saved = "\n".join(
        OmegaConf.to_yaml(part.model_dump()) for part in (global_config, experiment)
    )
    first = len(logged.lines)

    _, again = load(tmp_path, saved)

    assert [line for line in logged.lines[first:] if "ersion" in line[1]] == []
    assert len(experiment.tests[0].services) == 5
    for name, config in experiment.tests[0].services.items():
        reloaded = again.tests[0].services[name]
        assert reloaded.protocol.version == config.protocol.version
        merged = reloaded.implementation.version_config
        assert merged == config.implementation.version_config, name
        zz, port = (2, 6666) if shape == "version_config" else (1, 5555)
        assert (merged["server"]["zz"], merged["server"]["network"]["port"]) == (
            zz,
            port,
        ), name
        if type(config).VERSION_CLASS is not None:
            assert version_of(reloaded) == version_of(config), name
            assert version_of(reloaded)["server"]["zz"] == zz, name


@pytest.mark.parametrize("version", [MISSING, "rfc9000"], ids=["unnamed", "named"])
@pytest.mark.parametrize(
    ("block", "zz"),
    [(MISSING, 2), ({}, 2), ({"server": {"zz": 1}}, 1)],
    ids=["no-block", "empty-block", "block"],
)
@pytest.mark.parametrize("name", ["picoquic", "aioquic"])
def test_a_hand_written_version_config_is_merged_below_the_block(
    name, block, zz, version
):
    own = {"server": {"zz": 2, "yy": 2}}
    if version is not MISSING:
        own["version"] = version
    written = service(name, version=version, own=own)
    if block is not MISSING:
        written["version"] = block

    config = ServiceBuilder().build(written)

    file = version_file(name)
    merged = config.implementation.version_config
    assert merged["server"] == {**file["server"], "yy": 2, "zz": zz}
    assert merged["commit"] == file["commit"]
    if name == "picoquic":
        assert config.version.server == merged["server"]


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "plain"])
@pytest.mark.parametrize("own", [{}, {"version": "draft29"}], ids=["no-name", "other"])
def test_the_files_settings_replace_a_version_config_the_registry_cannot(
    stand_in, typed, own
):
    # The factory would attach nothing: the registry has no such plugin
    stand_in(typed)
    written = service("stand_in", version="rfc9000", own={**own, "server": {"zz": 2}})

    config = ServiceBuilder().build(written)

    assert config.implementation.version_config == yaml.safe_load(FILE)


@pytest.mark.parametrize(
    ("own", "names"),
    [
        ({"zz": 2}, "names no version"),
        ({"zz": 2, "version": "other"}, "names 'other'"),
        ({}, None),
    ],
    ids=["no-name", "other", "empty"],
)
@pytest.mark.parametrize(
    ("name", "kind", "protocol", "version"),
    [
        pytest.param("picoquic", "iut", "quic", "rfc9000", id="picoquic"),
        pytest.param("aioquic", "iut", "quic", "rfc9000", id="aioquic"),
        pytest.param(
            "panther_ivy",
            "testers",
            "minip",
            "functional",
            id="ivy-minip",
            marks=needs_ivy_tester,
        ),
    ],
)
def test_a_version_config_that_a_named_version_replaces_is_warned_of(
    logged, name, kind, protocol, version, own, names
):
    builder = ServiceBuilder()

    config = builder.build(service(name, kind, protocol, version, own))

    merged = config.implementation.version_config
    assert merged["version"] == version
    assert "zz" not in merged
    warnings = [
        f"Service 'server': its implementation.version_config {names} and is not "
        f"applied; protocol.version names {version!r}"
    ]
    assert logged.of("WARNING") == (warnings if names else [])
    assert builder.context.warnings == logged.of("WARNING")


@needs_ivy_tester
@pytest.mark.parametrize("own_version", [None, "functional"])
def test_a_minip_testers_version_config_gives_its_run_command(
    tmp_path, monkeypatch, factory_logged, own_version
):
    # As when the registry holds no file of this version
    monkeypatch.setattr(plugin_decorators, "get_version_config", lambda *args: None)
    path = IVY_TESTER / "version_configs" / "minip" / "functional.yaml"
    own = yaml.safe_load(path.read_text(encoding="utf-8"))
    del own["version"]
    if own_version:
        own.update(version=own_version, env={"ZZ": "1"})
    written = service("panther_ivy", "testers", "minip", "functional", own)
    del written["name"]
    written["implementation"]["test"] = "ping_client_test"
    loaded = load(tmp_path, experiment_text({"ivy": written}, tmp_path / "outputs"))

    manager = managers_of(tmp_path, *loaded)["ivy"]

    assert "server_port=" in manager.generate_run_command()["command_args"]
    assert manager.environments.get("ZZ") == ("1" if own_version else None)
    assert factory_logged.of("WARNING") == []


@needs_ivy_tester
def test_a_version_with_neither_settings_nor_an_entry_is_still_warned_of(
    tmp_path, monkeypatch, factory_logged
):
    monkeypatch.setattr(plugin_decorators, "get_version_config", lambda *args: None)
    written = service("panther_ivy", "testers", "minip")
    del written["name"]
    written["implementation"]["test"] = "ping_client_test"
    loaded = load(tmp_path, experiment_text({"ivy": written}, tmp_path / "outputs"))

    managers_of(tmp_path, *loaded)

    assert factory_logged.of("WARNING") == [
        "No version configuration found for panther_ivy:functional"
    ]


def test_a_hand_written_version_config_gives_way_to_a_named_version(tmp_path):
    written = service("aioquic", version="rfc9000", own={"server": {"zz": 2}})
    del written["name"]
    loaded = load(
        tmp_path, experiment_text({"aioquic_server": written}, tmp_path / "outputs")
    )

    manager = managers_of(tmp_path, *loaded)["aioquic_server"]

    attached = manager.service_config_to_test.implementation.version_config
    assert attached == get_version_config("aioquic", "rfc9000")


def test_the_factory_keeps_a_merged_version_config_of_the_services_version(tmp_path):
    written = {**service("aioquic"), "version": {"server": {"zz": 1}}}
    del written["name"]
    loaded = load(
        tmp_path, experiment_text({"aioquic_server": written}, tmp_path / "outputs")
    )
    merged = loaded[1].tests[0].services["aioquic_server"].implementation.version_config

    manager = managers_of(tmp_path, *loaded)["aioquic_server"]

    attached = manager.service_config_to_test.implementation.version_config
    assert attached == merged
    assert attached["server"]["zz"] == 1
    assert "zz" not in get_version_config("aioquic", "rfc9000")["server"]


def test_the_factory_takes_the_images_settings_from_the_registered_version(
    tmp_path, factory_logged
):
    # As a configuration built in code can hold it: the builder saw none of it
    written = service("aioquic")
    del written["name"]
    loaded = load(
        tmp_path, experiment_text({"aioquic_server": written}, tmp_path / "outputs")
    )
    config = loaded[1].tests[0].services["aioquic_server"]
    config.implementation.version_config = {
        "version": "rfc9000",
        "commit": "mine",
        "dependencies": [{"name": "d"}],
        "server": {"zz": 1},
    }

    manager = managers_of(tmp_path, *loaded)["aioquic_server"]

    registered = get_version_config("aioquic", "rfc9000")
    assert "dependencies" not in registered
    assert manager.service_config_to_test.implementation.version_config == {
        "version": "rfc9000",
        "commit": registered["commit"],
        "server": {"zz": 1},
    }
    assert factory_logged.of("WARNING") == []


def test_the_factory_replaces_the_version_config_of_another_version(tmp_path):
    # A version changed on a loaded configuration takes its own file
    written = service("picoquic")
    del written["name"]
    loaded = load(
        tmp_path, experiment_text({"picoquic_server": written}, tmp_path / "outputs")
    )
    config = loaded[1].tests[0].services["picoquic_server"]
    managers_of(tmp_path, *loaded)
    assert config.implementation.version_config["version"] == "rfc9000"
    config.protocol.version = "draft29"
    EventManager.reset_instance()
    PluginManager.reset_singleton()

    managers_of(tmp_path, *loaded)

    assert config.implementation.version_config == get_version_config(
        "picoquic", "draft29"
    )

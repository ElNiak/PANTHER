"""A protocol that a plugin has no start command templates for is refused at load.

The QUIC implementations render their start command from a folder that has the
name of the service's protocol in its path. With a misspelt name there is no such
folder, and no start command: the service is refused when the configuration is
loaded, before an image is built, with the protocols that the plugin does have.

A plugin that makes its command in another way takes a protocol of any name, and
so does a user's own plugin, which declares nothing about templates.
"""

import importlib.util
import logging
import os
import re
import sys
from pathlib import Path
from types import MappingProxyType

import pytest
import yaml
from click.testing import CliRunner

import panther
from panther.cli.core.main import cli
from panther.config import ConfigurationManager
from panther.config.core.components.builders import ServiceBuilder
from panther.config.core.components.validators import validate_config_dict
from panther.config.core.models.service import ImplementationType
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.core.utils.file_utils import spell_as_listed
from panther.plugins.core import plugin_decorators
from panther.plugins.core.plugin_config_resolver import PluginConfigResolver
from panther.plugins.plugin_manager import PluginManager
from panther.plugins.services.iut.quic.picoquic.config_schema import PicoquicConfig

SERVICES = Path(panther.__file__).resolve().parent / "plugins" / "services"
needs_ivy_tester = pytest.mark.skipif(
    not (SERVICES / "testers" / "panther_ivy" / "config_schema.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)
QUIC_PLUGINS = [
    "aioquic",
    "lsquic",
    "mvfst",
    "picoquic",
    "picoquic_shadow",
    "quant",
    "quic_go",
    "quiche",
    "quinn",
]
BUILDS = pytest.mark.parametrize("build", ["build", "build_with_port_registry"])
PICOQUICS = "available versions: draft27-vuln1, draft27-vuln2, draft29, rfc9000"
MISSING = object()

# Config classes of a user's own plugin: one that declares nothing, one made from
# a shipped plugin's, and one that asks for the check. None has version files
OWN = """
from typing import ClassVar

from panther.config.core.models.service import ServiceConfig
from panther.plugins.services.iut.quic.picoquic.config_schema import PicoquicConfig


class PlainConfig(ServiceConfig):
    pass


class DerivedConfig(PicoquicConfig):
    pass


class AskingConfig(ServiceConfig):
    RENDERS_PROTOCOL_TEMPLATES: ClassVar[bool] = True
"""


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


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
def own_plugin(tmp_path, monkeypatch):
    """Return a function that gives every service one of the OWN config classes."""

    def install(class_name):
        path = tmp_path / "own" / "config_schema.py"
        path.parent.mkdir()
        path.write_text(OWN)
        spec = importlib.util.spec_from_file_location("own_config_schema", path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        monkeypatch.setattr(
            PluginConfigResolver,
            "resolve_service_config_class",
            lambda *args: getattr(module, class_name),
        )

    return install


def service(name="picoquic", protocol="quik", version="rfc9000", kind="iut"):
    """Return a server's configuration, as a parsed YAML service."""
    config = {
        "name": "server",
        "implementation": {"name": name, "type": kind},
        "protocol": {"name": protocol, "role": "server"},
    }
    if version is not MISSING:
        config["protocol"]["version"] = version
    return config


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
                "steps": {"wait": 5},
            }
        ]
    }


def refusal(name="picoquic", protocol="quik", versions=PICOQUICS):
    """Return the text that refuses a protocol without templates."""
    return (
        f"{name} has no start command for protocol {protocol!r}, only for quic; "
        f"correct the protocol's name; {versions}"
    )


def manager_of(tmp_path, written):
    """Load a service as a run does, set it up and return its manager."""
    path = tmp_path / "experiment.yaml"
    data = {"paths": {"output_dir": str(tmp_path / "out")}, **experiment(srv=written)}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    global_config, loaded = ConfigurationManager().load_full_config(str(path))
    [test] = loaded.tests
    events = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("test_start_command")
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
    host.test_experiment_dir = str(tmp_path / "test")
    host.setup_services()
    [manager] = host.service_managers
    return manager


@BUILDS
@pytest.mark.parametrize(
    "version",
    ["rfc9000", "zz", MISSING, None],
    ids=["named", "no-file", "none", "null"],
)
@pytest.mark.parametrize(
    "protocol", ["quik", "http", "minip", "quic ", "quic\n", "qu\\ik"]
)
def test_the_refusal_names_the_protocol_and_those_there_are(protocol, version, build):
    with pytest.raises(ValueError) as refused:
        getattr(ServiceBuilder(), build)(service(protocol=protocol, version=version))

    assert str(refused.value) == refusal(protocol=protocol)


@pytest.mark.parametrize("name", QUIC_PLUGINS)
def test_every_quic_implementation_is_refused(name):
    with pytest.raises(ValueError, match=f"^{name} has no start command for protocol"):
        ServiceBuilder().build(service(name))


def test_every_plugin_that_renders_its_protocols_templates_says_so():
    renders, says_so = (
        {
            path.parent.name
            for path in SERVICES.glob(f"iut/*/*/{file}")
            if text in path.read_text(encoding="utf-8")
        }
        for file, text in (
            ("*.py", "self.render_commands("),
            ("config_schema.py", "RENDERS_PROTOCOL_TEMPLATES: ClassVar[bool] = True"),
        )
    )

    assert renders == says_so == set(QUIC_PLUGINS)


def test_a_version_that_cannot_be_built_is_not_offered():
    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service("aioquic", version="draft29"))

    assert str(refused.value) == refusal(
        "aioquic", versions="available versions: rfc9000"
    )


def test_a_plugin_without_version_files_is_refused_without_a_list(own_plugin):
    own_plugin("AskingConfig")

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service())

    assert str(refused.value) == (
        "picoquic has no start command for protocol 'quik', only for quic; "
        "correct the protocol's name"
    )


def test_the_protocol_under_the_implementation_is_the_one_that_is_checked():
    written = service(protocol="quic")
    written["implementation"]["protocol"] = service()["protocol"]

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(written)

    assert str(refused.value) == refusal()


def test_config_validate_a_run_and_the_web_form_say_the_same(tmp_path):
    data = experiment(
        one=service(),
        two=service("quiche"),
        three=service("ping_pong", version="functional"),
    )
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    lines = [
        f"service 'one': {refusal()}",
        f"service 'two': {refusal('quiche', versions='available versions: rfc9000')}",
    ]

    shown = CliRunner().invoke(cli, ["config", "validate", "--config", str(path)])
    with pytest.raises(Exception) as refused:
        ConfigurationManager().load_full_config(str(path))
    form = " ".join(error.message for error in validate_config_dict(data).errors)

    assert shown.exit_code != 0
    for text in (shown.output, str(refused.value), form):
        flat = re.sub(r"\s+", " ", text)
        assert [line in flat for line in lines] == [True, True]
        assert "service 'three'" not in flat


@pytest.mark.parametrize("name", QUIC_PLUGINS)
def test_a_quic_implementation_starts_as_before(tmp_path, name):
    command = manager_of(
        tmp_path, service(name, protocol="quic")
    ).generate_run_command()

    assert command["command_binary"]


@pytest.mark.parametrize(
    ("name", "version"), [("ping_pong", "functional"), ("frr_bgp", "rfc4271")]
)
@pytest.mark.parametrize("protocol", ["quik", "http"])
def test_a_plugin_that_needs_no_such_folder_starts_all_the_same(
    tmp_path, name, version, protocol
):
    command = manager_of(
        tmp_path, service(name, protocol, version)
    ).generate_run_command()

    assert command["command_binary"]


@pytest.mark.parametrize("class_name", ["PlainConfig", "DerivedConfig"])
@pytest.mark.parametrize("name", ["picoquic", "mine"])
def test_a_users_own_plugin_is_not_refused(own_plugin, name, class_name):
    own_plugin(class_name)

    config = ServiceBuilder().build(service(name))

    assert config.protocol.name == "quik"


def test_an_implementation_with_no_template_folder_at_all_is_not_refused(monkeypatch):
    monkeypatch.setattr(
        PluginConfigResolver,
        "resolve_service_config_class",
        lambda *args: PicoquicConfig,
    )

    assert ServiceBuilder().build(service("mine")).protocol.name == "quik"


def test_a_protocol_that_was_given_a_template_folder_is_not_refused(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "panther.plugins.services.command_templates.command_template_folder",
        lambda *args: str(tmp_path),
    )

    assert ServiceBuilder().build(service()).protocol.name == "quik"


@pytest.mark.parametrize(
    ("protocol", "error"),
    [(7, "should be a valid string"), ("", "should have at least 1 character")],
    ids=["number", "empty"],
)
def test_a_name_that_is_no_text_is_left_for_the_config_class_to_refuse(protocol, error):
    with pytest.raises(ValueError, match=error):
        ServiceBuilder().build(service(protocol=protocol))


def test_a_type_given_as_an_enum_member_is_checked_too():
    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service(kind=ImplementationType.IUT))

    assert str(refused.value) == refusal()


@pytest.fixture
def capitals_name_other_folders(monkeypatch):
    """Let a folder's name in capitals name no folder, as on Linux."""
    is_folder = os.path.isdir
    monkeypatch.setattr(
        os.path,
        "isdir",
        lambda path: not re.search("/(QUIC|Quic|QUIK|BGP|MINIP)/", str(path))
        and is_folder(path),
    )


@pytest.mark.parametrize(
    ("kind", "protocol", "name"),
    [("iut", "QUIC", "picoquic"), ("IUT", "Quic", "quinn")],
)
def test_capitals_name_the_plugins_folder_on_every_file_system(
    capitals_name_other_folders, kind, protocol, name
):
    written = service(name, protocol, "rfc9000", kind=kind)

    assert ServiceBuilder().build(written).protocol.name == "quic"
    # What the caller wrote stays as it is
    assert written["protocol"]["name"] == protocol


@needs_ivy_tester
@pytest.mark.parametrize(
    ("protocol", "version"),
    [("quic", "rfc9000"), ("bgp", "rfc4271"), ("minip", "functional")],
)
def test_the_ivy_tester_gets_the_name_of_its_models_folder(
    capitals_name_other_folders, protocol, version
):
    """The tester's container looks for its model by this name."""
    built = ServiceBuilder().build(
        service("panther_ivy", protocol.upper(), version, kind="testers")
    )

    assert built.protocol.name == protocol


@pytest.mark.parametrize(
    ("protocol", "named"),
    [("QUIK", "QUIK"), ("BGP", "bgp")],
    ids=["misspelt", "of-another-plugin"],
)
def test_a_wrong_name_in_capitals_is_refused_all_the_same(
    capitals_name_other_folders, protocol, named
):
    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service(protocol=protocol))

    assert str(refused.value) == refusal(protocol=named)


@BUILDS
@pytest.mark.parametrize("protocol", ["quic", "QUIC", "Quic"])
@pytest.mark.parametrize("name", ["picoquic", "mine"], ids=["shipped", "no-templates"])
def test_any_letter_case_is_the_registered_protocol(monkeypatch, name, protocol, build):
    """Also for a program with no folder of templates, as a new plugin has none."""
    monkeypatch.setattr(
        PluginConfigResolver,
        "resolve_service_config_class",
        lambda *args: PicoquicConfig,
    )

    built = getattr(ServiceBuilder(), build)(service(name, protocol))

    assert built.protocol.name == "quic"
    assert built.ports == ["4443:4443/udp"]


@BUILDS
@pytest.mark.parametrize("wrap", [dict, MappingProxyType])
@pytest.mark.parametrize("place", ["service", "implementation"])
def test_the_callers_protocol_keeps_the_name_it_was_written_with(place, wrap, build):
    written = service(protocol="QUIC")
    protocol = wrap(written["protocol"])
    if place == "service":
        written["protocol"] = protocol
    else:
        written["implementation"]["protocol"] = protocol

    assert getattr(ServiceBuilder(), build)(written).protocol.name == "quic"
    assert protocol["name"] == "QUIC"


@pytest.mark.parametrize("auto_fix", [True, False])
def test_a_program_that_has_no_name_is_left_for_the_config_class_to_refuse(auto_fix):
    written = service(None, "QUIC", kind="testers")

    with pytest.raises(ValueError, match="implementation.name"):
        ServiceBuilder().build(written, auto_fix=auto_fix)


def test_a_listed_name_is_taken_only_when_no_other_one_fits():
    folders = ["BGP", "bgp", "quic"]

    spelt = {
        name: spell_as_listed(name, folders)
        for name in ("bgp", "BGP", "Bgp", "bgq", "QUIC")
    }

    assert spelt == {
        "bgp": "bgp",
        "BGP": "BGP",
        "Bgp": "Bgp",
        "bgq": "bgq",
        "QUIC": "quic",
    }


def test_a_name_that_fits_two_folders_in_another_case_is_refused_by_name(
    capitals_name_other_folders, monkeypatch
):
    monkeypatch.setattr(
        "panther.plugins.services.command_templates.protocols_with_command_templates",
        lambda *args: ["QUIC", "quic"],
    )

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service(protocol="Quic"))

    assert str(refused.value) == refusal(protocol="Quic").replace(
        "only for quic", "only for QUIC, quic"
    )


def test_a_name_that_fits_two_registered_protocols_stays_as_written(monkeypatch):
    registered = {
        f"client_server:{name}": (object, {"name": name}) for name in ("COAP", "coap")
    }
    monkeypatch.setattr(plugin_decorators, "get_protocol_plugins", registered.copy)

    assert ServiceBuilder().build(service("mine", "CoAP")).protocol.name == "CoAP"


@pytest.mark.parametrize(
    ("kind", "protocol", "name", "folder"),
    [
        ("IUT", "quic", "picoquic", "iut/quic/picoquic/templates"),
        ("iut", "QUIC", "picoquic", "iut/quic/picoquic/templates"),
        ("iut", "QUIK", "picoquic", "iut/QUIK/picoquic/templates"),
        ("TESTERS", "quic", "panther_ivy", "testers/panther_ivy/templates/quic"),
    ],
)
def test_the_folder_has_its_own_spelling_and_a_wrong_name_the_written_one(
    kind, protocol, name, folder
):
    from panther.plugins.services.command_templates import command_template_folder

    path = command_template_folder(kind, protocol, name)

    assert path.endswith(f"/plugins/services/{folder}/")


def test_a_manager_looks_for_a_wrong_protocol_as_written(tmp_path):
    manager = manager_of(tmp_path, service("ping_pong", "QUIK", "functional"))

    assert manager.templates_dir.endswith("/services/iut/QUIK/ping_pong/templates/")

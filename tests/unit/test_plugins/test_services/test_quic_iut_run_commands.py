"""The run command of each QUIC IUT, built through the real plugin catalog.

Each manager is built as an experiment builds it: the config is loaded with
load_full_config, and the real test-case mixins' setup_services creates the
managers through a real PluginManager. generate_run_command() is then called
with no argument, as initialize_commands calls it. No Docker is needed.

lsquic, picoquic, picoquic_shadow, quant, mvfst, aioquic, quiche, quinn and
quic_go render their own templates and return the run_cmd dictionary. The
picoquic_shadow pair is built under docker_compose here, like the
others; its shipped tests run under shadow_ns. The last
tests read the text of the Dockerfiles that build the binaries these commands
name, and the commands PANTHER's entrypoint template runs in those images;
they build no image.
"""

import argparse
import copy
import getopt
import json
import logging
import posixpath
import re
import shlex
import shutil
import subprocess
import threading
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock
from urllib.parse import urlparse

import jinja2
import pytest
import yaml

import panther
from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.core.command_processor.models import (
    SHELL_BUILTINS,
    SHELL_CONTROL_STRUCTURES,
)
from panther.core.docker_builder.plugin_mixin import service_manager_docker_mixin
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.plugin_manager import PluginManager
from panther.plugins.services.iut.quic.aioquic.config_schema import AioquicConfig
from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

# lsquic v4.0.9's options (bin/prog.h PROG_OPTS, bin/http_server.c and
# bin/http_client.c getopt strings): the letters that take a value, and the
# letters that take none. Any other letter makes lsquic exit with status 1.
# http_server is believed to take -Q only when lsquic is built with
# HAVE_OPEN_MEMSTREAM; that is not checked against bin/http_server.c here.
# These tables cannot see a build without -Q (a run of the built image checks
# it).
_SHARED_VALUE = set("icmyLloHsSYzGA")
_SHARED_BARE = set("kWgjD")
SERVER_OPTIONS = (_SHARED_VALUE | set("yYnprwPQ"), _SHARED_BARE | set("h"))
CLIENT_OPTIONS = (
    _SHARED_VALUE | set("rRuPMnwHpqeTbd3907QC"),
    _SHARED_BARE | set("46BIKEhat"),
)

# quant's getopt strings (bin/server.c and bin/client.c of the quant the pinned
# ntap/quant image was built from). An unknown option, or an option missing its
# value, makes quant print its usage and exit. The client takes the URLs it
# requests as positional arguments.
QUANT_SERVER_OPTIONS = "hi:p:d:v:c:k:t:b:q:rl:x:og"
QUANT_CLIENT_OPTIONS = "hi:v:s:t:l:c:u36azb:wr:q:me:x:og" + "n"

STREAM_SETTINGS = [
    "init_max_stream_data_bidi_local=65536",
    "init_max_stream_data_bidi_remote=65536",
    "init_max_stream_data_uni=65536",
]

PAIR = """logging:
  level: ERROR
paths:
  output_dir: "{output_dir}"
docker:
  force_build_docker_image: false
tests:
  - name: "run commands"
    network_environment:
      type: docker_compose
    services:
      {server}_server:
        implementation:
          name: {server}
          type: iut
        protocol:
          name: quic
{version}          role: server
        ports:
          - "4443:4443"
{server_fields}
      {client}_client:
        implementation:
          name: {client}
          type: iut
        protocol:
          name: quic
{version}          role: client
          target: {server}_server
        ports:
          - "5001:5001"
{client_fields}
    steps:
      wait: 5
"""


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def fresh_singletons():
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    yield
    EventManager.reset_instance()
    PluginManager.reset_singleton()


def _fields(fields):
    return "".join(f"        {key}: {value}\n" for key, value in fields.items())


def build(
    tmp_path, server, client, server_fields=None, client_fields=None, version="rfc9000"
):
    """Return the managers setup_services builds for a server and a client, by name.

    A ``version`` of None leaves protocol.version out of both services, which
    then run rfc9000, QUIC's default version.
    """
    config = tmp_path / "pair.yaml"
    config.write_text(
        PAIR.format(
            output_dir=tmp_path / "outputs",
            server=server,
            client=client,
            version=f"          version: {version}\n" if version else "",
            server_fields=_fields(server_fields or {}),
            client_fields=_fields(client_fields or {}),
        )
    )
    return managers_of(tmp_path, config)


def managers_of(tmp_path, config):
    """Return the managers setup_services builds for a config file's one test."""
    global_config, experiment = ConfigurationManager().load_full_config(str(config))
    [test] = experiment.tests
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("quic-iut-run-commands-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = event_manager
    host.emitter_registry = EmitterRegistry(event_manager)
    host.plugin_manager = PluginManager(
        plugin_directories=None,
        event_manager=event_manager,
        global_config=global_config,
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    return {manager.service_name: manager for manager in host.service_managers}


def options(args, table):
    """Split lsquic arguments into (option, value) pairs, failing on any it rejects."""
    takes_value, bare = table
    tokens = shlex.split(args)
    pairs = []
    while tokens:
        token = tokens.pop(0)
        assert len(token) == 2 and token[0] == "-", f"not an lsquic option: {token!r}"
        letter = token[1]
        if letter in takes_value:
            assert tokens, f"{token} has no value"
            pairs.append((token, tokens.pop(0)))
        else:
            assert letter in bare, f"{token} is not an lsquic v4.0.9 option"
            pairs.append((token, None))
    return pairs


def engine_settings(pairs):
    return [value for option, value in pairs if option == "-o"]


def quant_options(args, optstring):
    """Split quant arguments into (option, value) pairs and the positional rest.

    getopt raises on an option quant's getopt string rejects, or on one missing
    its value; a bare option's value is "".
    """
    return getopt.getopt(shlex.split(args), optstring)


@pytest.mark.parametrize(
    ("server", "client", "expected"),
    [
        ("lsquic", "lsquic", {"lsquic_server": dict, "lsquic_client": dict}),
        ("aioquic", "quiche", {"aioquic_server": dict, "quiche_client": dict}),
        ("quinn", "quiche", {"quinn_server": dict, "quiche_client": dict}),
        ("quant", "quant", {"quant_server": dict, "quant_client": dict}),
        # A guard only: the mixin's "No run command implemented" placeholder
        # is a dictionary too. The mvfst tests below pin the command itself.
        ("mvfst", "mvfst", {"mvfst_server": dict, "mvfst_client": dict}),
        # A guard only, as for mvfst: the picoquic test below pins the binary.
        ("picoquic", "picoquic", {"picoquic_server": dict, "picoquic_client": dict}),
        # A guard only, as for mvfst: the picoquic_shadow tests below pin the
        # command itself.
        (
            "picoquic_shadow",
            "picoquic_shadow",
            {"picoquic_shadow_server": dict, "picoquic_shadow_client": dict},
        ),
        # A guard only, as for mvfst: the quic_go tests below pin the command.
        ("quic_go", "quic_go", {"quic_go_server": dict, "quic_go_client": dict}),
    ],
)
def test_each_quic_iut_returns_its_run_command_type(tmp_path, server, client, expected):
    managers = build(tmp_path, server, client)

    assert {
        name: type(manager.generate_run_command()) for name, manager in managers.items()
    } == expected


@pytest.mark.parametrize("version", ["rfc9000", None])
@pytest.mark.parametrize(
    "iut",
    [
        "picoquic",
        "picoquic_shadow",
        "quant",
        "lsquic",
        "aioquic",
        "mvfst",
        "quic_go",
        "quiche",
        "quinn",
    ],
)
def test_an_image_without_a_version_is_built_as_quics_default_version(
    tmp_path, monkeypatch, iut, version
):
    """The image's tag, commit and dependencies are those of rfc9000's file."""
    [plugin] = Path(panther.__file__).parent.glob(f"plugins/services/iut/quic/{iut}")
    rfc9000 = yaml.safe_load((plugin / "version_configs" / "rfc9000.yaml").read_text())
    manager = build(tmp_path, iut, iut, version=version)[f"{iut}_server"]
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

    assert builder.generate_image_tag.call_args.kwargs["version"] == "rfc9000"
    built = builder.build_image.call_args.kwargs["config"]
    assert built["version"] == "rfc9000"
    assert built["commit"] == rfc9000["commit"]
    assert built["dependencies"] == rfc9000.get("dependencies", [])


def test_the_picoquic_pair_runs_picoquicdemo(tmp_path):
    managers = build(tmp_path, "picoquic", "picoquic")

    assert {
        name: manager.generate_run_command()["command_binary"]
        for name, manager in managers.items()
    } == {
        "picoquic_server": "/opt/picoquic/picoquicdemo",
        "picoquic_client": "/opt/picoquic/picoquicdemo",
    }


# Stands for a role block that keeps its other keys but has no binary key.
_NO_BINARY = object()


def _picoquic_with_binary(tmp_path, role, binary):
    """Return a picoquic role's manager whose role block's binary is ``binary``.

    A ``binary`` of ``_NO_BINARY`` drops the key from the block.
    """
    manager = build(tmp_path, "picoquic", "picoquic")[f"picoquic_{role}"]
    version = manager.service_config_to_test.version
    block = copy.deepcopy(getattr(version, role))
    if binary is _NO_BINARY:
        del block["binary"]
    else:
        block["binary"] = binary
    setattr(version, role, block)
    return manager


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_picoquic_command_runs_the_role_blocks_binary_on_every_call(
    tmp_path, warnings_of, role
):
    manager = _picoquic_with_binary(
        tmp_path, role, {"dir": "/srv/picoquic", "name": "./bin/demo"}
    )
    warnings = warnings_of(manager)

    calls = [manager.generate_run_command() for _ in range(2)]

    assert [(call["command_binary"], call["working_dir"]) for call in calls] == [
        ("/srv/picoquic/bin/demo", "/srv/picoquic"),
        ("/srv/picoquic/bin/demo", "/srv/picoquic"),
    ]
    assert warnings == []


@pytest.mark.parametrize(
    ("binary", "command_binary", "working_dir", "missing"),
    [
        (
            {"name": "./bin/demo"},
            "/opt/picoquic/bin/demo",
            "/opt/picoquic",
            ["binary.dir"],
        ),
        (
            {"dir": "/srv/picoquic"},
            "/srv/picoquic/picoquicdemo",
            "/srv/picoquic",
            ["binary.name"],
        ),
        (
            {"dir": "  ", "name": 5},
            "/opt/picoquic/picoquicdemo",
            "/opt/picoquic",
            ["binary.dir", "binary.name"],
        ),
        (
            {"dir": "/srv/picoquic", "name": "./pico quicdemo"},
            "/srv/picoquic/picoquicdemo",
            "/srv/picoquic",
            ["binary.name"],
        ),
        (
            "/srv/dir/demo",
            "/opt/picoquic/picoquicdemo",
            "/opt/picoquic",
            ["binary.dir", "binary.name"],
        ),
        (
            ["/srv/picoquic", "./bin/demo"],
            "/opt/picoquic/picoquicdemo",
            "/opt/picoquic",
            ["binary.dir", "binary.name"],
        ),
        (
            None,
            "/opt/picoquic/picoquicdemo",
            "/opt/picoquic",
            ["binary.dir", "binary.name"],
        ),
        (
            _NO_BINARY,
            "/opt/picoquic/picoquicdemo",
            "/opt/picoquic",
            ["binary.dir", "binary.name"],
        ),
        (
            {"dir": "/srv/picoquic", "name": "."},
            "/srv/picoquic/picoquicdemo",
            "/srv/picoquic",
            ["binary.name"],
        ),
    ],
    ids=[
        "name-only",
        "dir-only",
        "blank-dir-number-name",
        "spaced-name",
        "text-binary",
        "list-binary",
        "null-binary",
        "no-binary",
        "dot-name",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_binary_key_takes_the_default_with_a_warning(
    tmp_path, warnings_of, role, binary, command_binary, working_dir, missing
):
    # A binary key is usable only as non-empty text holding no whitespace, no
    # quote, backslash, dollar sign or backquote, and only inside a binary
    # mapping; a name of "." would make the binary its own directory.
    manager = _picoquic_with_binary(tmp_path, role, binary)
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command["command_binary"] == command_binary
    assert command["working_dir"] == working_dir
    assert len(warnings) == len(missing)
    for warning, key in zip(warnings, missing):
        assert f"no usable {key} " in warning
        assert f"picoquic_{role}" in warning


@pytest.mark.parametrize(
    "binary", ["/srv/dir/demo", ["/srv/picoquic", "./bin/demo"]], ids=["text", "list"]
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_binary_that_is_not_a_mapping_is_named_in_each_warning(
    tmp_path, warnings_of, role, binary
):
    manager = _picoquic_with_binary(tmp_path, role, binary)
    warnings = warnings_of(manager)

    manager.generate_run_command()

    assert len(warnings) == 2
    for warning in warnings:
        assert f"binary {binary!r} is not a mapping" in warning


@pytest.mark.parametrize("binary", [None, _NO_BINARY], ids=["null-binary", "no-binary"])
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_block_without_a_binary_names_none_in_each_warning(
    tmp_path, warnings_of, role, binary
):
    # A missing binary is not a binary that is not a mapping: each warning
    # shows the None found for its key.
    manager = _picoquic_with_binary(tmp_path, role, binary)
    warnings = warnings_of(manager)

    manager.generate_run_command()

    assert warnings == [
        f"picoquic_{role}: the version config's block has no usable binary.dir "
        "(None); the rfc9000 default '/opt/picoquic' applies",
        f"picoquic_{role}: the version config's block has no usable binary.name "
        "(None); the rfc9000 default './picoquicdemo' applies",
    ]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("name", './pi"co'),
        ("name", "./pi'co"),
        ("name", "./pi\\co"),
        ("name", "./$HOME/demo"),
        ("name", "./`id`"),
        ("dir", '/srv/pi"co'),
        ("dir", "/srv/pi'co"),
        ("dir", "/srv/pi\\co"),
        ("dir", "/srv/$HOME"),
        ("dir", "/srv/`id`"),
    ],
    ids=[
        "name-double-quote",
        "name-single-quote",
        "name-backslash",
        "name-dollar",
        "name-backquote",
        "dir-double-quote",
        "dir-single-quote",
        "dir-backslash",
        "dir-dollar",
        "dir-backquote",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_shell_character_in_a_picoquic_binary_key_takes_the_default_with_a_warning(
    tmp_path, warnings_of, role, key, value
):
    # The run command is split with shlex, which reads a quote or a backslash,
    # and the working directory is put inside the entrypoint's double-quoted
    # cd, where a dollar sign or a backquote would expand.
    binary = {"dir": "/srv/picoquic", "name": "./bin/demo", key: value}
    default = {"dir": "/opt/picoquic", "name": "./picoquicdemo"}[key]
    manager = _picoquic_with_binary(tmp_path, role, binary)
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (command["command_binary"], command["working_dir"]) == {
        "dir": ("/opt/picoquic/bin/demo", "/opt/picoquic"),
        "name": ("/srv/picoquic/picoquicdemo", "/srv/picoquic"),
    }[key]
    assert warnings == [
        f"picoquic_{role}: the version config's block has no usable binary.{key} "
        f"({value!r}); the rfc9000 default {default!r} applies"
    ]


@pytest.mark.parametrize(
    ("directory", "name", "command_binary", "working_dir"),
    [
        ("/srv/picoquic/", "./bin/demo", "/srv/picoquic/bin/demo", "/srv/picoquic"),
        ("/srv//picoquic/.", "bin/demo", "/srv/picoquic/bin/demo", "/srv/picoquic"),
        ("/srv/picoquic/bin/..", "../demo", "/srv/demo", "/srv/picoquic"),
        # POSIX normpath alone keeps exactly two leading slashes; the working
        # directory starts with one.
        ("//srv/p", "demo", "/srv/p/demo", "/srv/p"),
        # An absolute name replaces the directory in the join, and the
        # binary's path keeps the name's two leading slashes. A guard: it pins
        # what the code does today.
        ("//srv/p", "//usr/bin/demo", "//usr/bin/demo", "/srv/p"),
    ],
    ids=[
        "trailing-slash",
        "double-slash-and-dot",
        "parent",
        "double-leading-slash",
        "absolute-name-with-two-leading-slashes",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_the_picoquic_working_directory_is_normalised_as_the_binary_path_is(
    tmp_path, warnings_of, role, directory, name, command_binary, working_dir
):
    manager = _picoquic_with_binary(tmp_path, role, {"dir": directory, "name": name})
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (command["command_binary"], command["working_dir"]) == (
        command_binary,
        working_dir,
    )
    assert warnings == []


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_binary_dir_of_dot_is_kept_without_a_warning(
    tmp_path, warnings_of, role
):
    # Only a name of "." is refused, as the binary would be its own directory;
    # a directory of "." is kept as written.
    manager = _picoquic_with_binary(tmp_path, role, {"dir": ".", "name": "./bin/demo"})
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (command["command_binary"], command["working_dir"]) == ("bin/demo", ".")
    assert warnings == []


@pytest.mark.parametrize("block", ["/srv/picoquic", ["binary"]], ids=["text", "list"])
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_role_block_that_is_not_a_mapping_runs_the_default_binary_silently(
    tmp_path, warnings_of, role, block
):
    manager = build(tmp_path, "picoquic", "picoquic")[f"picoquic_{role}"]
    setattr(manager.service_config_to_test.version, role, block)
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (command["command_binary"], command["working_dir"]) == (
        "/opt/picoquic/picoquicdemo",
        "/opt/picoquic",
    )
    assert warnings == []


@pytest.mark.parametrize("version", ["rfc9000", "draft29", None])
@pytest.mark.parametrize("role", ["server", "client"])
def test_the_shipped_picoquic_blocks_render_picoquicdemo_without_a_warning(
    tmp_path, warnings_of, role, version
):
    """Guard against over-warning: the shipped role blocks log no warning.

    Without protocol.version the service runs rfc9000, QUIC's default. The
    test also passes without the per-key binary fill; the binary block tests
    above show that the fill reads the block and warns.
    """
    manager = build(tmp_path, "picoquic", "picoquic", version=version)[
        f"picoquic_{role}"
    ]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (command["command_binary"], command["working_dir"]) == (
        "/opt/picoquic/picoquicdemo",
        "/opt/picoquic",
    )
    assert warnings == []


@pytest.mark.parametrize("role", ["server", "client"])
def test_an_empty_picoquic_role_block_runs_the_default_binary_without_a_warning(
    tmp_path, warnings_of, role
):
    manager = build(tmp_path, "picoquic", "picoquic")[f"picoquic_{role}"]
    setattr(manager.service_config_to_test.version, role, {})
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (command["command_binary"], command["working_dir"]) == (
        "/opt/picoquic/picoquicdemo",
        "/opt/picoquic",
    )
    assert warnings == []


def _picoquic_alpn(command):
    """Return the value of the one -a option of a picoquic run command."""
    args = shlex.split(command["command_args"])
    assert args.count("-a") == 1, args
    return args[args.index("-a") + 1]


# The ALPN each shipped picoquic version config gives both role blocks.
PICOQUIC_VERSION_ALPNS = [
    ("rfc9000", "hq-interop"),
    ("draft29", "hq-29"),
    ("draft27-vuln1", "hq-27"),
    ("draft27-vuln2", "hq-27"),
]


@pytest.mark.parametrize(("version", "alpn"), PICOQUIC_VERSION_ALPNS)
@pytest.mark.parametrize("role", ["server", "client"])
def test_the_picoquic_command_passes_its_role_blocks_alpn(
    tmp_path, warnings_of, role, version, alpn
):
    manager = build(tmp_path, "picoquic", "picoquic", version=version)[
        f"picoquic_{role}"
    ]
    block = getattr(manager.service_config_to_test.version, role)
    assert block["protocol"]["alpn"] == {"param": "-a", "value": alpn}
    warnings = warnings_of(manager)

    assert _picoquic_alpn(manager.generate_run_command()) == alpn
    assert warnings == []


@pytest.mark.parametrize("version", ["rfc9000", "draft29"])
@pytest.mark.parametrize("role", ["server", "client"])
def test_the_picoquic_alpn_field_wins_over_the_role_blocks_alpn(
    tmp_path, warnings_of, role, version
):
    name = f"picoquic_{role}"
    plain = build(tmp_path, "picoquic", "picoquic", version=version)[name]
    expected = shlex.split(plain.generate_run_command()["command_args"])
    expected[expected.index("-a") + 1] = "h3"
    (tmp_path / "h3").mkdir()
    manager = build(
        tmp_path / "h3",
        "picoquic",
        "picoquic",
        server_fields={"alpn": "h3"},
        client_fields={"alpn": "h3"},
        version=version,
    )[name]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert _picoquic_alpn(command) == "h3"
    # Only the ALPN changes.
    assert shlex.split(command["command_args"]) == expected
    assert warnings == []


def _draft29_picoquic(tmp_path, role, change=None):
    """Return a draft29 picoquic manager, ``change`` applied to its role block."""
    manager = build(tmp_path, "picoquic", "picoquic", version="draft29")[
        f"picoquic_{role}"
    ]
    if change is not None:
        version = manager.service_config_to_test.version
        block = copy.deepcopy(getattr(version, role))
        change(block)
        setattr(version, role, block)
    return manager


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "h3 h3-29",
        "h3\tx",
        "h3\xa0x",
        'h3"',
        "h3'",
        "h3\\x",
        "h3$x",
        "h3`x`",
    ],
    ids=[
        "empty",
        "blank",
        "space",
        "tab",
        "no-break-space",
        "double-quote",
        "single-quote",
        "backslash",
        "dollar",
        "backquote",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_alpn_field_passes_the_role_blocks_alpn_with_a_warning(
    tmp_path, warnings_of, role, value
):
    # The loader takes any text for the field, so a user who writes several
    # ALPNs, or a value the run command cannot pass, is told which one runs.
    manager = _draft29_picoquic(tmp_path, role)
    manager.service_config_to_test.alpn = value
    warnings = warnings_of(manager)

    assert _picoquic_alpn(manager.generate_run_command()) == "hq-29"
    assert warnings == [
        f"picoquic_{role}: the service config has no usable alpn ({value!r}); "
        "the version config's ALPN 'hq-29' applies"
    ]


@pytest.mark.parametrize("value", ["h3 h3-29", ""], ids=["space", "empty"])
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_alpn_field_in_the_yaml_loads_and_gets_a_warning(
    tmp_path, warnings_of, role, value
):
    # The value goes through the loader, as a user's config file gives it: the
    # field takes it, and the run command passes the role block's ALPN.
    fields = {"alpn": json.dumps(value)}
    manager = build(
        tmp_path,
        "picoquic",
        "picoquic",
        server_fields=fields,
        client_fields=fields,
        version="draft29",
    )[f"picoquic_{role}"]
    assert manager.service_config_to_test.alpn == value
    warnings = warnings_of(manager)

    assert _picoquic_alpn(manager.generate_run_command()) == "hq-29"
    assert warnings == [
        f"picoquic_{role}: the service config has no usable alpn ({value!r}); "
        "the version config's ALPN 'hq-29' applies"
    ]


@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_alpn_field_and_block_alpn_each_get_a_warning(
    tmp_path, warnings_of, role
):
    # Each warning names the ALPN that runs: here neither source is usable.
    manager = _draft29_picoquic(
        tmp_path, role, lambda block: _set(block, "protocol.alpn.value", "")
    )
    manager.service_config_to_test.alpn = "h3 h3-29"
    warnings = warnings_of(manager)

    assert _picoquic_alpn(manager.generate_run_command()) == "hq-interop"
    assert warnings == [
        f"picoquic_{role}: the service config has no usable alpn ('h3 h3-29'); "
        "the rfc9000 default 'hq-interop' applies",
        f"picoquic_{role}: the version config's block has no usable "
        "protocol.alpn.value (''); the rfc9000 default 'hq-interop' applies",
    ]


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_usable_picoquic_alpn_field_does_not_read_the_role_blocks_alpn(
    tmp_path, warnings_of, role
):
    # A guard: the block is read only when the field is not usable, so its
    # unusable ALPN, which does not run, logs nothing.
    manager = _draft29_picoquic(
        tmp_path, role, lambda block: _set(block, "protocol.alpn.value", "")
    )
    manager.service_config_to_test.alpn = "h3"
    warnings = warnings_of(manager)

    assert _picoquic_alpn(manager.generate_run_command()) == "h3"
    assert warnings == []


@pytest.mark.parametrize(
    ("change", "found"),
    [
        (
            lambda block: _set(block, "protocol.alpn", "hq-29"),
            "protocol.alpn 'hq-29' is not a mapping",
        ),
        (lambda block: _drop(block, "protocol.alpn.value"), "None"),
        (lambda block: _set(block, "protocol.alpn.value", None), "None"),
        (lambda block: _set(block, "protocol.alpn.value", ""), "''"),
        (lambda block: _set(block, "protocol.alpn.value", " "), "' '"),
        (lambda block: _set(block, "protocol.alpn.value", "hq 29"), "'hq 29'"),
        (lambda block: _set(block, "protocol.alpn.value", 'hq"29'), "'hq\"29'"),
        (lambda block: _set(block, "protocol.alpn.value", "hq$29"), "'hq$29'"),
        (lambda block: _set(block, "protocol.alpn.value", "hq`29`"), "'hq`29`'"),
        (lambda block: _set(block, "protocol.alpn.value", 29), "29"),
    ],
    ids=[
        "text-alpn",
        "no-value",
        "null-value",
        "empty-value",
        "blank-value",
        "space-value",
        "double-quote-value",
        "dollar-value",
        "backquote-value",
        "number-value",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_role_block_alpn_passes_hq_interop_with_a_warning(
    tmp_path, warnings_of, role, change, found
):
    manager = _draft29_picoquic(tmp_path, role, change)
    warnings = warnings_of(manager)

    assert _picoquic_alpn(manager.generate_run_command()) == "hq-interop"
    assert warnings == [
        f"picoquic_{role}: the version config's block has no usable "
        f"protocol.alpn.value ({found}); the rfc9000 default 'hq-interop' applies"
    ]


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _drop(block, "protocol.alpn"),
        lambda block: _set(block, "protocol.alpn", None),
        lambda block: _set(block, "protocol", "hq-29"),
        lambda block: _drop(block, "protocol"),
    ],
    ids=["no-alpn", "null-alpn", "text-protocol", "no-protocol"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_role_block_without_an_alpn_passes_hq_interop_silently(
    tmp_path, warnings_of, role, change
):
    manager = _draft29_picoquic(tmp_path, role, change)
    warnings = warnings_of(manager)

    assert _picoquic_alpn(manager.generate_run_command()) == "hq-interop"
    assert warnings == []


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_role_block_that_is_not_a_mapping_passes_hq_interop(
    tmp_path, warnings_of, role
):
    manager = build(tmp_path, "picoquic", "picoquic", version="draft29")[
        f"picoquic_{role}"
    ]
    setattr(manager.service_config_to_test.version, role, "hq-29")
    warnings = warnings_of(manager)

    assert _picoquic_alpn(manager.generate_run_command()) == "hq-interop"
    assert warnings == []


# The four shipped picoquic version configs.
PICOQUIC_VERSIONS = ["rfc9000", "draft29", "draft27-vuln1", "draft27-vuln2"]

# The qlog pair each shipped picoquic server block renders, by version: only
# the rfc9000 server block's qlog names a directory, which picoquic's -q takes.
# The other server blocks' qlogs name a file path and render nothing.
PICOQUIC_SERVER_QLOGS = {"rfc9000": ["-q", "/app/logs/artifacts"]}


@pytest.mark.parametrize("version", PICOQUIC_VERSIONS)
@pytest.mark.parametrize("role", ["server", "client"])
def test_the_shipped_picoquic_blocks_keep_their_arguments(tmp_path, role, version):
    manager = build(tmp_path, "picoquic", "picoquic", version=version)[
        f"picoquic_{role}"
    ]
    block = getattr(manager.service_config_to_test.version, role)
    alpn = block["protocol"]["alpn"]["value"]
    extra = shlex.split(block["protocol"]["additional_parameters"])

    args = shlex.split(manager.generate_run_command()["command_args"])

    if role == "server":
        qlog = PICOQUIC_SERVER_QLOGS.get(version, [])
        # The certificate pair comes first; this test does not read its paths.
        assert args[0:4:2] == ["-c", "-k"]
        assert args[4:] == ["-a", alpn, *extra, *qlog, "-p", "4443"]
    else:
        expected = [
            "-a",
            alpn,
            block["ticket_file"]["param"],
            block["ticket_file"]["file"],
            *extra,
            "-v",
            block["initial_version"],
            "picoquic_server",
            "4443",
        ]
        assert sorted(args) == sorted(expected)
        assert args[-2:] == ["picoquic_server", "4443"]


@pytest.mark.parametrize("version", PICOQUIC_VERSIONS)
@pytest.mark.parametrize(
    "interface",
    [None, {"param": "-e", "value": "eth0"}],
    ids=["no-interface", "interface"],
)
def test_the_picoquic_client_passes_its_role_arguments_after_the_alpn(
    tmp_path, interface, version
):
    # The ticket pair, the additional parameters and -v come in that order
    # after the ALPN, and before the interface pair, the target and the port.
    manager = build(tmp_path, "picoquic", "picoquic", version=version)[
        "picoquic_client"
    ]
    block = copy.deepcopy(manager.service_config_to_test.version.client)
    if interface is not None:
        block["network"]["interface"] = interface
    manager.service_config_to_test.version.client = block
    interface_pair = [] if interface is None else ["-e", "eth0"]

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == [
        "-a",
        block["protocol"]["alpn"]["value"],
        "-T",
        "/opt/ticket/ticket.key",
        *shlex.split(block["protocol"]["additional_parameters"]),
        "-v",
        block["initial_version"],
        *interface_pair,
        "picoquic_server",
        "4443",
    ]


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_null_picoquic_additional_parameters_renders_no_argument(tmp_path, role):
    manager = _draft29_picoquic(
        tmp_path,
        role,
        lambda block: _set(block, "protocol.additional_parameters", None),
    )

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert "None" not in args
    assert "-D" not in args


@pytest.mark.parametrize(
    "value",
    [["-D", "-L"], [], {}, 10, 0, False, "-l 'x"],
    ids=["list", "empty-list", "mapping", "number", "zero", "false", "open-quote"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_additional_parameters_names_the_service_and_the_value(
    tmp_path, role, value
):
    # Not text, or text with an unbalanced quote: refused as lsquic and
    # picoquic_shadow refuse it, naming the service, the block and the value.
    manager = _draft29_picoquic(
        tmp_path,
        role,
        lambda block: _set(block, "protocol.additional_parameters", value),
    )

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"picoquic_{role}" in message
    assert f"{role} additional_parameters {value!r}" in message


@pytest.mark.parametrize(
    "block", [None, "hq-29", ["ticket_file"]], ids=["null", "text", "list"]
)
def test_a_picoquic_client_without_a_usable_block_passes_the_default_ticket(
    tmp_path, warnings_of, block
):
    manager = build(tmp_path, "picoquic", "picoquic")["picoquic_client"]
    manager.service_config_to_test.version.client = block
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == [
        "-a",
        "hq-interop",
        "-T",
        "/opt/ticket/ticket.key",
        "picoquic_server",
        "4443",
    ]
    assert warnings == []


@pytest.mark.parametrize(
    ("change", "pair"),
    [
        (
            lambda block: _drop(block, "ticket_file"),
            ["-T", "/opt/ticket/ticket.key"],
        ),
        (
            lambda block: _set(block, "ticket_file", "/srv/ticket.key"),
            ["-T", "/opt/ticket/ticket.key"],
        ),
        (
            lambda block: _set(block, "ticket_file", {"file": "/srv/ticket.key"}),
            ["-T", "/srv/ticket.key"],
        ),
        (
            lambda block: _set(block, "ticket_file", {"param": "--ticket"}),
            ["--ticket", "/opt/ticket/ticket.key"],
        ),
        (
            lambda block: _set(block, "ticket_file.file", "/srv/ticket.key"),
            ["-T", "/srv/ticket.key"],
        ),
    ],
    ids=["no-ticket-file", "text", "no-param", "no-file", "both-keys"],
)
def test_a_picoquic_client_ticket_file_takes_each_missing_key_from_the_default(
    tmp_path, change, pair
):
    manager = _draft29_picoquic(tmp_path, "client", change)

    args = shlex.split(manager.generate_run_command()["command_args"])

    start = args.index(pair[0])
    assert args[start : start + 2] == pair


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "initial_version", None),
        lambda block: _set(block, "initial_version", ""),
        lambda block: _drop(block, "initial_version"),
    ],
    ids=["null", "empty", "absent"],
)
def test_a_picoquic_client_with_a_null_or_empty_initial_version_passes_no_version(
    tmp_path, change
):
    manager = _draft29_picoquic(tmp_path, "client", change)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert "-v" not in args
    assert "None" not in args
    assert args[-2:] == ["picoquic_server", "4443"]


@pytest.mark.parametrize(
    "qlog",
    [
        {"param": "-q", "dir": "/srv/qlogs"},
        {"param": "-q", "dir": "/srv/qlogs", "path": "/srv/qlogs/server.qlog"},
    ],
    ids=["param-and-dir", "with-a-path"],
)
def test_a_picoquic_server_qlog_renders_its_pair_after_the_additional_parameters(
    tmp_path, warnings_of, qlog
):
    # picoquic's -q takes the directory the server writes its qlogs into. The
    # block's param and dir are passed as written, after its additional
    # parameters and before the port; any other key of the qlog is not passed.
    manager = _draft29_picoquic(
        tmp_path, "server", lambda block: _set(block, "logging.qlog", qlog)
    )
    block = manager.service_config_to_test.version.server
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args[4:] == [
        "-a",
        "hq-29",
        *shlex.split(block["protocol"]["additional_parameters"]),
        "-q",
        "/srv/qlogs",
        "-p",
        "4443",
    ]
    assert warnings == []


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "logging.qlog.dir", ""),
        lambda block: _set(block, "logging.qlog.dir", "  "),
        lambda block: _set(block, "logging.qlog.param", ""),
        lambda block: _set(block, "logging.qlog.param", " \t"),
        lambda block: _drop(block, "logging.qlog.dir"),
        lambda block: _drop(block, "logging.qlog.param"),
        lambda block: _set(
            block,
            "logging.qlog",
            {"param": "-q", "path": "/app/logs/artifacts/server.qlog"},
        ),
        lambda block: _set(block, "logging.qlog.dir", 5),
        lambda block: _set(block, "logging.qlog.param", None),
        lambda block: _set(block, "logging.qlog", None),
        lambda block: _set(block, "logging.qlog", "-q /app/logs/artifacts"),
        lambda block: _set(block, "logging.qlog", ["-q", "/app/logs/artifacts"]),
        lambda block: _drop(block, "logging.qlog"),
        lambda block: _set(block, "logging", None),
        lambda block: _set(block, "logging", "/app/logs/artifacts"),
        lambda block: _drop(block, "logging"),
    ],
    ids=[
        "empty-dir",
        "blank-dir",
        "empty-param",
        "blank-param",
        "no-dir",
        "no-param",
        "file-path-form",
        "non-text-dir",
        "null-param",
        "null-qlog",
        "text-qlog",
        "list-qlog",
        "no-qlog",
        "null-logging",
        "text-logging",
        "no-logging",
    ],
)
def test_an_unusable_picoquic_server_qlog_renders_no_q_without_a_warning(
    tmp_path, warnings_of, warnings_of_every_logger, change
):
    # A qlog is rendered only with both its param and its dir set to text that
    # is not blank; otherwise the server passes no -q, nothing is taken in its
    # place, and no logger warns about it, the manager's or any other. A qlog
    # that names a file path instead of a directory is one of these.
    manager = build(tmp_path, "picoquic", "picoquic")["picoquic_server"]
    version = manager.service_config_to_test.version
    block = copy.deepcopy(version.server)
    _set(block, "logging.qlog", {"param": "-q", "dir": "/app/logs/artifacts"})
    change(block)
    version.server = block
    warnings = warnings_of(manager)
    warnings_of_any_logger = warnings_of_every_logger()

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args[4:] == [
        "-a",
        "hq-interop",
        *shlex.split(block["protocol"]["additional_parameters"]),
        "-p",
        "4443",
    ]
    assert warnings == []
    assert warnings_of_any_logger == []


@pytest.mark.parametrize("version", PICOQUIC_VERSIONS)
def test_the_picoquic_client_passes_no_qlog_from_a_usable_client_block(
    tmp_path, version
):
    # Only the server block's qlog is rendered: a client block whose qlog has
    # a param and a dir still passes no -q.
    manager = build(tmp_path, "picoquic", "picoquic", version=version)[
        "picoquic_client"
    ]
    block = copy.deepcopy(manager.service_config_to_test.version.client)
    _set(block, "logging.qlog", {"param": "-q", "dir": "/app/logs/artifacts"})
    manager.service_config_to_test.version.client = block

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == [
        "-a",
        block["protocol"]["alpn"]["value"],
        "-T",
        "/opt/ticket/ticket.key",
        *shlex.split(block["protocol"]["additional_parameters"]),
        "-v",
        block["initial_version"],
        "picoquic_server",
        "4443",
    ]


PICOQUIC_SHADOW_SERVER_ARGS = [
    "-c",
    "/opt/certs/cert.pem",
    "-k",
    "/opt/certs/key.pem",
    "-a",
    "hq-interop",
    "-l",
    "-",
    "-n",
    "servername",
    "-D",
    "-L",
    "-e",
    "eth0",
    "-p",
    "4443",
]
PICOQUIC_SHADOW_CLIENT_ARGS = (
    "-c /opt/certs/cert.pem -k /opt/certs/key.pem -T /opt/ticket/ticket.key"
    " -a hq-interop -l - -D -L -e lo -v 00000001"
    " @{picoquic_shadow_server:ip} 4443"
)


def _with_picoquic_shadow_block(manager, role, change):
    """Apply ``change`` to a copy of a picoquic_shadow manager's role block."""
    version = manager.service_config_to_test.version
    block = copy.deepcopy(getattr(version, role))
    change(block)
    setattr(version, role, block)


def test_the_picoquic_shadow_pair_runs_picoquicdemo_from_its_version_config(
    tmp_path,
):
    managers = build(tmp_path, "picoquic_shadow", "picoquic_shadow")

    runs = {
        name: manager.initialize_commands()["run_cmd"]
        for name, manager in managers.items()
    }

    assert {
        name: (run["command_binary"], run["working_dir"]) for name, run in runs.items()
    } == {
        "picoquic_shadow_server": ("/opt/picoquic/picoquicdemo", "/opt/picoquic"),
        "picoquic_shadow_client": ("/opt/picoquic/picoquicdemo", "/opt/picoquic"),
    }


def test_the_picoquic_shadow_server_listens_with_its_certificate(tmp_path):
    server = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        "picoquic_shadow_server"
    ]

    command = server.generate_run_command()

    assert shlex.split(command["command_args"]) == PICOQUIC_SHADOW_SERVER_ARGS
    assert command["environment"] == {}
    assert command["timeout"] == server.service_config_to_test.timeout


def test_the_picoquic_shadow_client_targets_the_server(tmp_path):
    # The target is the network environment's address placeholder, left
    # unquoted so that the environment's replacement leaves a bare address.
    client = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        "picoquic_shadow_client"
    ]

    command = client.generate_run_command()

    assert command["command_args"] == PICOQUIC_SHADOW_CLIENT_ARGS
    assert command["command_args"].endswith(" @{picoquic_shadow_server:ip} 4443")


@pytest.mark.parametrize(
    ("version", "initial_version"),
    [
        ("rfc9000", "00000001"),
        ("draft29", "ff00001d"),
        ("draft27", "ff00001b"),
        (None, "00000001"),
    ],
)
def test_the_picoquic_shadow_client_proposes_the_quic_version_of_its_version_file(
    tmp_path, warnings_of, version, initial_version
):
    # Both role blocks name the QUIC version, and only the client's command
    # passes it: the server's command is the same for every version file.
    managers = build(tmp_path, "picoquic_shadow", "picoquic_shadow", version=version)
    warnings = [warnings_of(manager) for manager in managers.values()]
    server = managers["picoquic_shadow_server"]
    client = managers["picoquic_shadow_client"]

    server_args = server.generate_run_command()["command_args"]
    client_args = client.generate_run_command()["command_args"]

    assert client_args == PICOQUIC_SHADOW_CLIENT_ARGS.replace(
        "-v 00000001", f"-v {initial_version}"
    )
    assert shlex.split(server_args) == PICOQUIC_SHADOW_SERVER_ARGS
    server_block = server.service_config_to_test.version.server
    assert server_block["initial_version"] == initial_version
    assert warnings == [[], []]


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        (
            "server",
            "-c /opt/certs/cert.pem -k /opt/certs/key.pem -a hq-interop -p 4443",
        ),
        (
            "client",
            "-c /opt/certs/cert.pem -k /opt/certs/key.pem -T /opt/ticket/ticket.key"
            " -a hq-interop @{picoquic_shadow_server:ip} 4443",
        ),
    ],
    ids=["server", "client"],
)
def test_a_picoquic_shadow_version_without_a_role_block_uses_the_rfc9000_defaults(
    tmp_path, warnings_of, role, expected
):
    # The defaults carry no additional parameters, interface or initial
    # version: those options are left out.
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    setattr(manager.service_config_to_test.version, role, {})
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command["command_binary"] == "/opt/picoquic/picoquicdemo"
    assert command["working_dir"] == "/opt/picoquic"
    assert command["command_args"] == expected
    assert warnings == []


@pytest.mark.parametrize(
    ("binary", "missing"),
    [
        ({"dir": "", "name": "./picoquicdemo"}, ["binary.dir"]),
        ({"dir": "  ", "name": "./picoquicdemo"}, ["binary.dir"]),
        ({"dir": "/opt/picoquic", "name": "./pico quicdemo"}, ["binary.name"]),
        ({"dir": 5, "name": None}, ["binary.dir", "binary.name"]),
        ("/opt/picoquic/picoquicdemo", ["binary.dir", "binary.name"]),
    ],
    ids=["empty-dir", "blank-dir", "spaced-name", "number-and-none", "not-a-mapping"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_shadow_binary_key_takes_the_default_with_a_warning(
    tmp_path, warnings_of, role, binary, missing
):
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(
        manager, role, lambda block: _set(block, "binary", binary)
    )
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command["command_binary"] == "/opt/picoquic/picoquicdemo"
    assert command["working_dir"] == "/opt/picoquic"
    assert len(warnings) == len(missing)
    for warning, key in zip(warnings, missing):
        assert f"no usable {key} " in warning
        assert f"picoquic_shadow_{role}" in warning


@pytest.mark.parametrize("value", [10, 0, False, [], {}, "-l 'x"])
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_shadow_additional_parameters_names_the_value(
    tmp_path, role, value
):
    # Not text, or text with an unbalanced quote: refused as lsquic, quant
    # and mvfst refuse it, naming the service, the block and the value.
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(
        manager,
        role,
        lambda block: _set(block, "protocol.additional_parameters", value),
    )

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"picoquic_shadow_{role}" in message
    assert f"{role} additional_parameters {value!r}" in message


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_shadow_protocol_that_is_not_a_mapping_names_the_service(
    tmp_path, role
):
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(
        manager, role, lambda block: _set(block, "protocol", "-l -")
    )

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    assert f"picoquic_shadow_{role}" in str(raised.value)
    assert f"{role} protocol '-l -' is not a mapping" in str(raised.value)


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_null_picoquic_shadow_additional_parameters_renders_no_argument(
    tmp_path, role
):
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(
        manager,
        role,
        lambda block: _set(block, "protocol.additional_parameters", None),
    )

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert "None" not in args
    assert "-D" not in args
    assert ["-e", "eth0" if role == "server" else "lo"] == args[
        args.index("-e") : args.index("-e") + 2
    ]


def _picoquic_shadow_args(role, interface=True, port="4443"):
    """Return the argument list the rfc9000 role block renders for ``role``.

    ``interface`` False leaves the -e option out; ``port`` replaces 4443, the
    last argument of both roles.
    """
    if role == "server":
        args = list(PICOQUIC_SHADOW_SERVER_ARGS)
    else:
        args = shlex.split(PICOQUIC_SHADOW_CLIENT_ARGS)
    if not interface:
        index = args.index("-e")
        del args[index : index + 2]
    args[-1] = port
    return args


@pytest.mark.parametrize(
    ("role", "change", "interface"),
    [
        ("server", lambda block: _drop(block, "certificates"), True),
        ("client", lambda block: _drop(block, "certificates"), True),
        ("server", lambda block: _drop(block, "certificates.cert"), True),
        ("client", lambda block: _drop(block, "certificates.key"), True),
        ("server", lambda block: _drop(block, "network"), False),
        ("client", lambda block: _drop(block, "network"), False),
        ("client", lambda block: _set(block, "network", None), False),
        ("server", lambda block: _drop(block, "network.interface"), False),
        ("client", lambda block: _drop(block, "ticket_file"), True),
        ("server", lambda block: _drop(block, "protocol.alpn"), True),
        ("client", lambda block: _drop(block, "protocol.alpn"), True),
        ("server", lambda block: _set(block, "protocol.alpn", None), True),
        ("client", lambda block: _set(block, "network.interface", None), False),
        ("server", lambda block: _set(block, "certificates", None), True),
        ("client", lambda block: _set(block, "certificates.cert", None), True),
        ("server", lambda block: _set(block, "certificates.key", None), True),
        ("client", lambda block: _set(block, "ticket_file", None), True),
    ],
    ids=[
        "server-no-certificates",
        "client-no-certificates",
        "server-no-cert",
        "client-no-key",
        "server-no-network",
        "client-no-network",
        "client-null-network",
        "server-no-interface",
        "client-no-ticket-file",
        "server-no-alpn",
        "client-no-alpn",
        "server-null-alpn",
        "client-null-interface",
        "server-null-certificates",
        "client-null-cert",
        "server-null-key",
        "client-null-ticket-file",
    ],
)
def test_a_picoquic_shadow_block_without_a_piece_renders_the_rfc9000_piece_silently(
    tmp_path, warnings_of, role, change, interface
):
    # The rfc9000 pieces equal the version config's, so only a dropped
    # network or interface changes the command: it loses its -e option.
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(manager, role, change)
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == _picoquic_shadow_args(role, interface=interface)
    assert warnings == []


@pytest.mark.parametrize(
    ("role", "change", "keys"),
    [
        (
            "server",
            lambda block: _drop(block, "certificates.cert.file"),
            ["certificates.cert.file"],
        ),
        (
            "client",
            lambda block: _drop(block, "certificates.cert.param"),
            ["certificates.cert.param"],
        ),
        (
            "server",
            lambda block: _set(block, "certificates.key.file", None),
            ["certificates.key.file"],
        ),
        (
            "client",
            lambda block: _set(block, "certificates.key.file", 5),
            ["certificates.key.file"],
        ),
        (
            "server",
            lambda block: _set(block, "certificates.cert.file", ""),
            ["certificates.cert.file"],
        ),
        (
            "client",
            lambda block: _set(block, "certificates.key.param", "  "),
            ["certificates.key.param"],
        ),
        (
            "server",
            lambda block: _set(block, "certificates.cert", {}),
            ["certificates.cert.param", "certificates.cert.file"],
        ),
        (
            "client",
            lambda block: _drop(block, "ticket_file.file"),
            ["ticket_file.file"],
        ),
        (
            "client",
            lambda block: _set(block, "ticket_file.param", ["-T"]),
            ["ticket_file.param"],
        ),
    ],
    ids=[
        "server-cert-without-file",
        "client-cert-without-param",
        "server-null-key-file",
        "client-number-key-file",
        "server-empty-cert-file",
        "client-blank-key-param",
        "server-empty-cert",
        "client-ticket-without-file",
        "client-list-ticket-param",
    ],
)
def test_a_partial_picoquic_shadow_certificate_or_ticket_takes_each_key_with_a_warning(
    tmp_path, warnings_of, role, change, keys
):
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(manager, role, change)
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == _picoquic_shadow_args(role)
    assert len(warnings) == len(keys)
    for warning, key in zip(warnings, keys):
        assert warning.startswith(
            f"picoquic_shadow_{role}: the version config's {role} block has no "
            f"usable {key} ("
        )


@pytest.mark.parametrize(
    ("role", "change", "key", "default_file", "file"),
    [
        (
            "server",
            lambda block: _set(block, "certificates.cert", {"file": "/srv/c.pem"}),
            "certificates.cert.param",
            "/opt/certs/cert.pem",
            "/srv/c.pem",
        ),
        (
            "client",
            lambda block: _set(block, "certificates.cert", {"file": "/srv/c.pem"}),
            "certificates.cert.param",
            "/opt/certs/cert.pem",
            "/srv/c.pem",
        ),
        (
            "client",
            lambda block: _set(block, "ticket_file", {"file": "/srv/t.key"}),
            "ticket_file.param",
            "/opt/ticket/ticket.key",
            "/srv/t.key",
        ),
    ],
    ids=["server-cert-file-only", "client-cert-file-only", "client-ticket-file-only"],
)
def test_a_partial_picoquic_shadow_piece_keeps_its_usable_key(
    tmp_path, warnings_of, role, change, key, default_file, file
):
    # Only the unusable key comes from the rfc9000 piece: the piece's own
    # file, which differs from the default's, is the one rendered.
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(manager, role, change)
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == [
        file if arg == default_file else arg for arg in _picoquic_shadow_args(role)
    ]
    assert len(warnings) == 1
    assert warnings[0].startswith(
        f"picoquic_shadow_{role}: the version config's {role} block has no "
        f"usable {key} ("
    )


# The rfc9000 piece each certificate or ticket key of a role block falls back to.
PICOQUIC_SHADOW_DEFAULT_PIECES = {
    "certificates": {
        "cert": {"param": "-c", "file": "/opt/certs/cert.pem"},
        "key": {"param": "-k", "file": "/opt/certs/key.pem"},
    },
    "certificates.cert": {"param": "-c", "file": "/opt/certs/cert.pem"},
    "certificates.key": {"param": "-k", "file": "/opt/certs/key.pem"},
    "ticket_file": {"param": "-T", "file": "/opt/ticket/ticket.key"},
}


@pytest.mark.parametrize(
    ("role", "key", "value"),
    [
        ("server", "certificates", "-c /srv/cert.pem -k /srv/key.pem"),
        ("client", "certificates", "-c /srv/cert.pem -k /srv/key.pem"),
        ("server", "certificates", ["/srv/cert.pem", "/srv/key.pem"]),
        ("client", "certificates", ""),
        ("server", "certificates.cert", "-c /srv/cert.pem"),
        ("client", "certificates.cert", "-c /srv/cert.pem"),
        ("client", "certificates.cert", ["-c", "/srv/cert.pem"]),
        ("server", "certificates.key", "/srv/key.pem"),
        ("client", "certificates.key", "/srv/key.pem"),
        ("server", "certificates.key", False),
        ("client", "ticket_file", "/srv/ticket.key"),
        ("client", "ticket_file", ["-T", "/srv/ticket.key"]),
        ("client", "ticket_file", 0),
    ],
    ids=[
        "server-text-certificates",
        "client-text-certificates",
        "server-list-certificates",
        "client-empty-text-certificates",
        "server-text-cert",
        "client-text-cert",
        "client-list-cert",
        "server-text-key",
        "client-text-key",
        "server-false-key",
        "client-text-ticket-file",
        "client-list-ticket-file",
        "client-zero-ticket-file",
    ],
)
def test_a_picoquic_shadow_piece_that_is_not_a_mapping_takes_the_default_with_a_warning(
    tmp_path, warnings_of, role, key, value
):
    # A piece that is present but is not a mapping is named, as an unusable
    # ALPN is; a missing or null piece stays silent (the test above).
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(manager, role, lambda block: _set(block, key, value))
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == _picoquic_shadow_args(role)
    assert warnings == [
        f"picoquic_shadow_{role}: the version config's {role} block has no "
        f"usable {key} ({value!r}); the rfc9000 default "
        f"{PICOQUIC_SHADOW_DEFAULT_PIECES[key]!r} applies"
    ]


@pytest.mark.parametrize(
    ("change", "key", "interface"),
    [
        (
            lambda block: _set(block, "protocol.alpn", "hq-interop"),
            "protocol.alpn",
            True,
        ),
        (lambda block: _drop(block, "protocol.alpn.value"), "protocol.alpn", True),
        (lambda block: _drop(block, "protocol.alpn.param"), "protocol.alpn", True),
        (lambda block: _set(block, "protocol.alpn.value", 5), "protocol.alpn", True),
        (lambda block: _set(block, "protocol.alpn.value", ""), "protocol.alpn", True),
        (lambda block: _set(block, "protocol.alpn", {}), "protocol.alpn", True),
        (
            lambda block: _set(block, "network.interface", "eth0"),
            "network.interface",
            False,
        ),
        (
            lambda block: _drop(block, "network.interface.value"),
            "network.interface",
            False,
        ),
        (
            lambda block: _drop(block, "network.interface.param"),
            "network.interface",
            False,
        ),
        (
            lambda block: _set(block, "network.interface.value", True),
            "network.interface",
            False,
        ),
        (
            lambda block: _set(block, "network.interface.value", -1),
            "network.interface",
            False,
        ),
        (
            lambda block: _set(block, "network.interface", {}),
            "network.interface",
            False,
        ),
        (
            lambda block: _set(block, "network.interface", ""),
            "network.interface",
            False,
        ),
        (
            lambda block: _set(block, "network.interface", False),
            "network.interface",
            False,
        ),
    ],
    ids=[
        "text-alpn",
        "alpn-without-value",
        "alpn-without-param",
        "number-alpn-value",
        "empty-alpn-value",
        "empty-alpn",
        "text-interface",
        "interface-without-value",
        "interface-without-param",
        "boolean-interface-value",
        "negative-interface-value",
        "empty-interface",
        "empty-text-interface",
        "false-interface",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_shadow_option_is_replaced_or_left_out_with_a_warning(
    tmp_path, warnings_of, role, change, key, interface
):
    # An unusable ALPN takes the rfc9000 ALPN; the rfc9000 defaults hold no
    # interface, so an unusable interface renders no -e option.
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(manager, role, change)
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == _picoquic_shadow_args(role, interface=interface)
    assert len(warnings) == 1
    assert warnings[0].startswith(
        f"picoquic_shadow_{role}: the version config's {role} block has no "
        f"usable {key} ("
    )


@pytest.mark.parametrize("index", [2, 0])
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_numeric_picoquic_shadow_interface_index_renders_without_a_warning(
    tmp_path, warnings_of, role, index
):
    # picoquicdemo reads -e's value as a decimal interface index, the form
    # YAML loads ``value: 2`` in.
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(
        manager, role, lambda block: _set(block, "network.interface.value", index)
    )
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    expected = _picoquic_shadow_args(role)
    expected[expected.index("-e") + 1] = str(index)
    assert args == expected
    assert warnings == []


@pytest.mark.parametrize(
    ("change", "found", "interface"),
    [
        (
            lambda block: _set(block, "network", "x"),
            "network 'x' is not a mapping",
            False,
        ),
        (
            lambda block: _set(block, "network", [4443]),
            "network [4443] is not a mapping",
            False,
        ),
        (lambda block: _set(block, "network", {}), "(None)", False),
        (lambda block: _drop(block, "network.port"), "(None)", True),
        (lambda block: _set(block, "network.port", None), "(None)", True),
        (lambda block: _set(block, "network.port", "quic"), "('quic')", True),
        (lambda block: _set(block, "network.port", ""), "('')", True),
        (lambda block: _set(block, "network.port", 0), "(0)", True),
        (lambda block: _set(block, "network.port", -1), "(-1)", True),
        (lambda block: _set(block, "network.port", 70000), "(70000)", True),
        (lambda block: _set(block, "network.port", True), "(True)", True),
        (lambda block: _set(block, "network.port", "004443"), "('004443')", True),
        (
            lambda block: _set(block, "network.port", "4443 -x evil"),
            "('4443 -x evil')",
            True,
        ),
    ],
    ids=[
        "text-network",
        "list-network",
        "empty-network",
        "no-port",
        "null-port",
        "word-port",
        "empty-port",
        "zero-port",
        "negative-port",
        "port-above-65535",
        "boolean-port",
        "zero-padded-port",
        "port-with-arguments",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_picoquic_shadow_port_takes_the_default_with_a_warning(
    tmp_path, warnings_of, role, change, found, interface
):
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(manager, role, change)
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == _picoquic_shadow_args(role, interface=interface)
    assert len(warnings) == 1
    assert warnings[0].startswith(
        f"picoquic_shadow_{role}: the version config's block has no usable "
        "network.port ("
    )
    assert found in warnings[0]


@pytest.mark.parametrize("port", [5443, "5443", "04443"])
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_usable_picoquic_shadow_port_renders_without_a_warning(
    tmp_path, warnings_of, role, port
):
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(
        manager, role, lambda block: _set(block, "network.port", port)
    )
    warnings = warnings_of(manager)

    args = shlex.split(manager.generate_run_command()["command_args"])

    assert args == _picoquic_shadow_args(role, port=str(port))
    assert warnings == []


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "certificates.cert.file", "/opt/certs/o'brien.pem"),
        lambda block: _set(block, "protocol.alpn.value", 'hq"interop'),
    ],
    ids=["quoted-cert-file", "quoted-alpn-value"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_shadow_value_holding_a_quote_names_the_service_and_the_block(
    tmp_path, role, change
):
    manager = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        f"picoquic_shadow_{role}"
    ]
    _with_picoquic_shadow_block(manager, role, change)

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    assert str(raised.value) == (
        f"picoquic_shadow_{role}: the version config's {role} block renders "
        "arguments that cannot be split into shell words (No closing quotation)"
    )


def test_a_quote_in_the_picoquic_shadow_clients_target_names_the_target(tmp_path):
    # The target comes from the experiment config: the version config's
    # client block is not blamed for it.
    client = build(tmp_path, "picoquic_shadow", "picoquic_shadow")[
        "picoquic_shadow_client"
    ]
    target = "srv'x"
    client.service_config_to_test.protocol.target = target

    with pytest.raises(ValueError) as raised:
        client.generate_run_command()

    assert str(raised.value) == (
        f"picoquic_shadow_client: the experiment config's protocol.target "
        f"{target!r} cannot be split into shell words (No closing quotation)"
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda block: _set(block, "protocol.additional_parameters", 0),
            "{role} additional_parameters 0 cannot be split into shell words "
            "(not text)",
        ),
        (
            lambda block: _set(block, "protocol", "-l -"),
            "{role} protocol '-l -' is not a mapping",
        ),
        (
            lambda block: _set(
                block, "certificates.cert.file", "/opt/certs/o'brien.pem"
            ),
            "{role} block renders arguments that cannot be split into shell "
            "words (No closing quotation)",
        ),
    ],
    ids=["non-text-additional-parameters", "text-protocol", "quoted-cert-file"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_picoquic_shadow_command_override_does_not_spare_a_refusal(
    tmp_path, role, change, message
):
    """Pin the refusals under an override: initialize_commands still raises.

    initialize_commands renders the run command before it puts the service's
    command_override in its place, so a refused role block is refused even
    though the override would replace the whole command.
    """
    manager = build(
        tmp_path,
        "picoquic_shadow",
        "picoquic_shadow",
        **{f"{role}_fields": {"command_override": '"/bin/echo hi"'}},
    )[f"picoquic_shadow_{role}"]
    assert manager.service_config_to_test.command_override == "/bin/echo hi"
    _with_picoquic_shadow_block(manager, role, change)

    with pytest.raises(ValueError) as raised:
        manager.initialize_commands()

    assert str(raised.value) == (
        f"picoquic_shadow_{role}: the version config's " + message.format(role=role)
    )


def test_the_lsquic_server_binds_every_address_with_its_certificate(tmp_path):
    server = build(tmp_path, "lsquic", "lsquic")["lsquic_server"]

    command = server.generate_run_command()

    assert command["command_binary"] == "/opt/lsquic/bin/http_server"
    assert command["working_dir"] == "/opt/lsquic"
    assert command["environment"] == {
        "LD_LIBRARY_PATH": "/opt/lsquic/lib",
        "LSQUIC_LOGS_DIR": "/app/logs/artifacts",
    }
    pairs = options(command["command_args"], SERVER_OPTIONS)
    assert pairs == [
        ("-s", "0.0.0.0:4443"),
        ("-c", "servername,/opt/certs/cert.pem,/opt/certs/key.pem"),
        ("-Q", "hq-interop"),
        ("-r", "/var/www"),
        ("-L", "debug"),
    ]
    assert server.initialize_commands()["run_cmd"] == command


def test_the_lsquic_client_targets_the_server_with_its_sni(tmp_path):
    client = build(tmp_path, "lsquic", "lsquic")["lsquic_client"]

    command = client.generate_run_command()

    assert command["command_binary"] == "/opt/lsquic/bin/http_client"
    assert command["working_dir"] == "/opt/lsquic"
    pairs = options(command["command_args"], CLIENT_OPTIONS)
    assert pairs[:5] == [
        ("-s", "lsquic_server:4443"),
        ("-H", "servername"),
        ("-Q", "hq-interop"),
        ("-p", "/"),
        ("-M", "GET"),
    ]
    assert pairs[5:] == [("-L", "debug")] + [("-p", "/index.html")] * 5 + [
        ("-4", None),
        ("-r", "20"),
    ]
    assert client.initialize_commands()["run_cmd"] == command


def test_the_lsquic_fields_feed_their_options(tmp_path):
    managers = build(
        tmp_path,
        "lsquic",
        "lsquic",
        server_fields={"doc_root": "/srv/www"},
        client_fields={"request_path": "data/file.bin", "method": "POST"},
    )

    server_pairs = options(
        managers["lsquic_server"].generate_run_command()["command_args"], SERVER_OPTIONS
    )
    client_pairs = options(
        managers["lsquic_client"].generate_run_command()["command_args"], CLIENT_OPTIONS
    )

    assert ("-r", "/srv/www") in server_pairs
    assert ("-r", "/var/www") not in server_pairs
    assert client_pairs[3:5] == [("-p", "/data/file.bin"), ("-M", "POST")]


def test_no_engine_setting_is_passed_when_none_is_set(tmp_path):
    managers = build(tmp_path, "lsquic", "lsquic")

    assert (
        engine_settings(
            options(
                managers["lsquic_server"].generate_run_command()["command_args"],
                SERVER_OPTIONS,
            )
        )
        == []
    )
    assert (
        engine_settings(
            options(
                managers["lsquic_client"].generate_run_command()["command_args"],
                CLIENT_OPTIONS,
            )
        )
        == []
    )


def test_the_stream_data_and_handshake_timeout_become_engine_settings(tmp_path):
    fields = {"initial_max_stream_data": 65536, "handshake_timeout": 5}
    managers = build(
        tmp_path, "lsquic", "lsquic", server_fields=fields, client_fields=fields
    )

    for name, table in (
        ("lsquic_server", SERVER_OPTIONS),
        ("lsquic_client", CLIENT_OPTIONS),
    ):
        args = managers[name].generate_run_command()["command_args"]
        assert engine_settings(options(args, table)) == STREAM_SETTINGS + [
            "handshake_to=5000000"
        ], name


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("handshake_timeout", 0),
        ("handshake_timeout", -1),
        # lsquic reads handshake_to's microseconds with atoi, whose behaviour
        # is undefined above INT_MAX (2147483647).
        ("handshake_timeout", 2148),
        ("initial_max_stream_data", -1),
        # lsquic reads the three init_max_stream_data_* settings with atoi,
        # whose behaviour is undefined above INT_MAX (2147483647).
        ("initial_max_stream_data", 2147483648),
        ("debug_level", 8),
        ("idle_timeout", -1),
        # lsquic's engine refuses an idle timeout above 600 seconds.
        ("idle_timeout", 601),
        ("initial_max_data", -1),
        # lsquic reads init_max_data with atoi, whose behaviour is undefined
        # above INT_MAX (2147483647).
        ("initial_max_data", 2147483648),
        ("max_packet_size", -1),
        # lsquic keeps max_udp_payload_size_rx in an unsigned short.
        ("max_packet_size", 65536),
    ],
)
def test_a_bad_lsquic_value_is_refused_when_the_config_loads(tmp_path, field, value):
    with pytest.raises(ValueError, match=field):
        build(tmp_path, "lsquic", "lsquic", client_fields={field: value})


@pytest.mark.parametrize(
    "field", ["initial_max_data", "initial_max_stream_data", "handshake_timeout"]
)
def test_each_lsquic_atoi_bound_is_described_by_what_atoi_leaves_undefined(field):
    """The bound's description says why it is there, without overstating atoi.

    Above INT_MAX (2147483647) atoi's behaviour is undefined in C, which is
    what the bound avoids; the description does not claim that atoi reads no
    larger number.
    """
    description = LsquicConfig.model_fields[field].description

    assert (
        "atoi (test_common.c), whose behaviour is undefined above INT_MAX "
        "(2147483647)" in description
    )
    assert "reads no" not in description


def test_the_largest_stream_data_the_bound_allows_is_passed_as_it_stands(tmp_path):
    server = build(
        tmp_path,
        "lsquic",
        "lsquic",
        server_fields={"initial_max_stream_data": 2147483647},
    )["lsquic_server"]

    args = server.generate_run_command()["command_args"]

    assert engine_settings(options(args, SERVER_OPTIONS)) == [
        "init_max_stream_data_bidi_local=2147483647",
        "init_max_stream_data_bidi_remote=2147483647",
        "init_max_stream_data_uni=2147483647",
    ]


@pytest.mark.parametrize(
    ("value", "warned"),
    [(1, True), (1000, True), (1199, True), (0, False), (1200, False), (1350, False)],
)
def test_a_max_packet_size_below_1200_is_passed_with_a_warning(
    tmp_path, warnings_of, value, warned
):
    # RFC 9000 (section 18.2) makes a max_udp_payload_size below 1200 invalid;
    # the value still passes, so a test can send it to a peer. 0 sets no limit.
    server = build(
        tmp_path, "lsquic", "lsquic", server_fields={"max_packet_size": value}
    )["lsquic_server"]
    warnings = warnings_of(server)

    args = server.generate_run_command()["command_args"]

    assert engine_settings(options(args, SERVER_OPTIONS)) == [
        f"max_udp_payload_size_rx={value}"
    ]
    if warned:
        assert len(warnings) == 1
        assert "lsquic_server" in warnings[0]
        assert f"max_packet_size {value} " in warnings[0]
        assert "1200" in warnings[0]
    else:
        assert warnings == []


def test_the_optional_engine_settings_are_passed_when_set(tmp_path):
    fields = {
        "idle_timeout": 30,
        "initial_max_data": 1048576,
        "max_packet_size": 1350,
        "enable_push": "false",
    }
    managers = build(
        tmp_path, "lsquic", "lsquic", server_fields=fields, client_fields=fields
    )

    for name, table in (
        ("lsquic_server", SERVER_OPTIONS),
        ("lsquic_client", CLIENT_OPTIONS),
    ):
        args = managers[name].generate_run_command()["command_args"]
        assert engine_settings(options(args, table)) == [
            "idle_timeout=30",
            "init_max_data=1048576",
            "max_udp_payload_size_rx=1350",
            "support_push=0",
        ], name


@pytest.mark.parametrize(
    ("field", "value", "setting"),
    [
        ("idle_timeout", 30, "idle_timeout=30"),
        ("initial_max_data", 1048576, "init_max_data=1048576"),
        ("max_packet_size", 1350, "max_udp_payload_size_rx=1350"),
        # The bounds lsquic can read are passed as they stand.
        ("idle_timeout", 0, "idle_timeout=0"),
        ("idle_timeout", 600, "idle_timeout=600"),
        ("initial_max_data", 0, "init_max_data=0"),
        ("initial_max_data", 2147483647, "init_max_data=2147483647"),
        ("max_packet_size", 0, "max_udp_payload_size_rx=0"),
        ("max_packet_size", 65535, "max_udp_payload_size_rx=65535"),
        # lsquic parses this handshake timeout, but a server's engine refuses
        # one above about 16 seconds when it starts (lsquic_engine.c), so this
        # server would not run with it.
        ("handshake_timeout", 2147, "handshake_to=2147000000"),
        ("enable_push", "true", "support_push=1"),
        ("enable_push", "false", "support_push=0"),
    ],
)
def test_each_optional_engine_setting_is_passed_alone(tmp_path, field, value, setting):
    server = build(tmp_path, "lsquic", "lsquic", server_fields={field: value})[
        "lsquic_server"
    ]

    args = server.generate_run_command()["command_args"]

    assert engine_settings(options(args, SERVER_OPTIONS)) == [setting]


def test_the_engine_settings_keep_their_order(tmp_path):
    fields = {"initial_max_stream_data": 65536, "handshake_timeout": 5}
    fields.update({"idle_timeout": 30, "enable_push": "true"})
    server = build(tmp_path, "lsquic", "lsquic", server_fields=fields)["lsquic_server"]

    args = server.generate_run_command()["command_args"]

    assert engine_settings(options(args, SERVER_OPTIONS)) == STREAM_SETTINGS + [
        "handshake_to=5000000",
        "idle_timeout=30",
        "support_push=1",
    ]


@pytest.mark.parametrize(
    ("level", "name"),
    [(0, "emerg"), (1, "alert"), (2, "crit"), (3, "error")]
    + [(4, "warn"), (5, "notice"), (6, "info"), (7, "debug")],
)
def test_the_debug_level_replaces_the_version_configs_log_level(tmp_path, level, name):
    managers = build(
        tmp_path,
        "lsquic",
        "lsquic",
        server_fields={"debug_level": level},
        client_fields={"debug_level": level},
    )

    server_pairs = options(
        managers["lsquic_server"].generate_run_command()["command_args"], SERVER_OPTIONS
    )
    client_pairs = options(
        managers["lsquic_client"].generate_run_command()["command_args"], CLIENT_OPTIONS
    )

    assert server_pairs[-1] == ("-L", name)
    assert [pair for pair in server_pairs if pair[0] == "-L"] == [("-L", name)]
    # The client's -L keeps its place, before the version config's paths.
    assert client_pairs[5] == ("-L", name)
    assert [pair for pair in client_pairs if pair[0] == "-L"] == [("-L", name)]
    assert client_pairs[6:] == [("-p", "/index.html")] * 5 + [
        ("-4", None),
        ("-r", "20"),
    ]


def test_without_a_version_config_lsquic_uses_the_rfc9000_defaults(tmp_path):
    # The plugin factory gave lsquic a version config: it is taken away here.
    managers = build(tmp_path, "lsquic", "lsquic")
    server, client = managers["lsquic_server"], managers["lsquic_client"]
    for manager in (server, client):
        manager.service_config_to_test.implementation.version_config = {}

    server_command = server.generate_run_command()
    client_command = client.generate_run_command()

    assert server_command["command_binary"] == "/opt/lsquic/bin/http_server"
    assert server_command["working_dir"] == "/opt/lsquic"
    assert options(server_command["command_args"], SERVER_OPTIONS) == [
        ("-s", "0.0.0.0:4443"),
        ("-c", "servername,/opt/certs/cert.pem,/opt/certs/key.pem"),
        ("-Q", "hq-interop"),
        ("-r", "/var/www"),
    ]
    assert client_command["command_binary"] == "/opt/lsquic/bin/http_client"
    assert client_command["working_dir"] == "/opt/lsquic"
    assert options(client_command["command_args"], CLIENT_OPTIONS) == [
        ("-s", "lsquic_server:4443"),
        ("-H", "servername"),
        ("-Q", "hq-interop"),
        ("-p", "/"),
        ("-M", "GET"),
    ]
    assert server.initialize_commands()["run_cmd"] == server_command
    assert client.initialize_commands()["run_cmd"] == client_command


def test_the_lsquic_fallback_blocks_render_the_rfc9000_version_configs_command(
    tmp_path,
):
    # The fallback role blocks copy the rfc9000 version config's binary, port,
    # ALPN, SNI and certificate domain by hand. With the version config's own
    # additional parameters left out, which the fallback does not copy, both
    # render one command.
    managers = build(tmp_path, "lsquic", "lsquic")
    for name in ("lsquic_server", "lsquic_client"):
        manager = managers[name]
        implementation = manager.service_config_to_test.implementation
        version_config = copy.deepcopy(implementation.version_config)
        for role in ("server", "client"):
            del version_config[role]["protocol"]["additional_parameters"]
        implementation.version_config = version_config
        from_the_version_config = manager.generate_run_command()

        implementation.version_config = {}

        assert manager.generate_run_command() == from_the_version_config, name


def test_without_a_version_config_the_debug_level_is_the_only_log_level(tmp_path):
    server = build(tmp_path, "lsquic", "lsquic", server_fields={"debug_level": 6})[
        "lsquic_server"
    ]
    server.service_config_to_test.implementation.version_config = {}

    pairs = options(server.generate_run_command()["command_args"], SERVER_OPTIONS)

    assert [pair for pair in pairs if pair[0] == "-L"] == [("-L", "info")]


def test_a_server_block_without_a_domain_uses_servername(tmp_path):
    server = build(tmp_path, "lsquic", "lsquic")["lsquic_server"]
    implementation = server.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    del version_config["server"]["certificates"]["domain"]
    implementation.version_config = version_config

    pairs = options(server.generate_run_command()["command_args"], SERVER_OPTIONS)

    assert ("-c", "servername,/opt/certs/cert.pem,/opt/certs/key.pem") in pairs


def test_a_role_block_without_a_binary_uses_the_default_binary(tmp_path):
    client = build(tmp_path, "lsquic", "lsquic")["lsquic_client"]
    implementation = client.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    del version_config["client"]["binary"]
    implementation.version_config = version_config

    command = client.generate_run_command()

    assert command["command_binary"] == "/opt/lsquic/bin/http_client"
    assert command["working_dir"] == "/opt/lsquic"
    # The rest of the block still applies.
    assert ("-L", "debug") in options(command["command_args"], CLIENT_OPTIONS)


def _render_with_binary(tmp_path, warnings_of, role, binary):
    """Render a lsquic role's command with its block's binary replaced.

    Returns:
        The run command and the warnings the manager logged while rendering.
    """
    manager = build(tmp_path, "lsquic", "lsquic")[f"lsquic_{role}"]
    implementation = manager.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    version_config[role]["binary"] = binary
    implementation.version_config = version_config
    warnings = warnings_of(manager)
    return manager.generate_run_command(), warnings


@pytest.mark.parametrize(
    ("binary", "command_binary", "working_dir", "missing"),
    [
        (
            {"name": "./bin/custom"},
            "/opt/lsquic/bin/custom",
            "/opt/lsquic",
            "binary.dir",
        ),
        (
            {"dir": "/srv/lsquic"},
            "/srv/lsquic/bin/http_{role}",
            "/srv/lsquic",
            "binary.name",
        ),
    ],
    ids=["name-only", "dir-only"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_lsquic_binary_block_takes_only_its_missing_key_from_the_default(
    tmp_path, warnings_of, role, binary, command_binary, working_dir, missing
):
    command, warnings = _render_with_binary(tmp_path, warnings_of, role, binary)

    assert command["command_binary"] == command_binary.format(role=role)
    assert command["working_dir"] == working_dir
    assert len(warnings) == 1
    assert f"no usable {missing} " in warnings[0]
    assert f"lsquic_{role}" in warnings[0]


@pytest.mark.parametrize(
    ("binary", "command_binary", "working_dir", "missing"),
    [
        (
            {"dir": "/srv/lsquic", "name": "  "},
            "/srv/lsquic/bin/http_{role}",
            "/srv/lsquic",
            ["binary.name"],
        ),
        (
            {"dir": "   ", "name": "./bin/custom"},
            "/opt/lsquic/bin/custom",
            "/opt/lsquic",
            ["binary.dir"],
        ),
        (
            {"dir": 5, "name": "./bin/custom"},
            "/opt/lsquic/bin/custom",
            "/opt/lsquic",
            ["binary.dir"],
        ),
        (
            {"dir": "/srv/lsquic", "name": True},
            "/srv/lsquic/bin/http_{role}",
            "/srv/lsquic",
            ["binary.name"],
        ),
        (
            "./bin/custom",
            "/opt/lsquic/bin/http_{role}",
            "/opt/lsquic",
            ["binary.dir", "binary.name"],
        ),
        (
            ["/srv/lsquic", "./bin/custom"],
            "/opt/lsquic/bin/http_{role}",
            "/opt/lsquic",
            ["binary.dir", "binary.name"],
        ),
        (
            {"dir": "/srv/lsquic", "name": {"path": "./bin/custom"}},
            "/srv/lsquic/bin/http_{role}",
            "/srv/lsquic",
            ["binary.name"],
        ),
        (
            {"dir": ["/srv/lsquic"], "name": "./bin/custom"},
            "/opt/lsquic/bin/custom",
            "/opt/lsquic",
            ["binary.dir"],
        ),
        (
            None,
            "/opt/lsquic/bin/http_{role}",
            "/opt/lsquic",
            ["binary.dir", "binary.name"],
        ),
        (
            5,
            "/opt/lsquic/bin/http_{role}",
            "/opt/lsquic",
            ["binary.dir", "binary.name"],
        ),
        (
            True,
            "/opt/lsquic/bin/http_{role}",
            "/opt/lsquic",
            ["binary.dir", "binary.name"],
        ),
        (
            {"dir": "/srv/lsquic", "name": "\t"},
            "/srv/lsquic/bin/http_{role}",
            "/srv/lsquic",
            ["binary.name"],
        ),
        (
            {"dir": "\n", "name": "./bin/custom"},
            "/opt/lsquic/bin/custom",
            "/opt/lsquic",
            ["binary.dir"],
        ),
        (
            {"dir": "/srv/lsquic", "name": None},
            "/srv/lsquic/bin/http_{role}",
            "/srv/lsquic",
            ["binary.name"],
        ),
        # A space, a tab, a carriage return or a line feed in the path would
        # split it into a path and arguments; any other whitespace, such as
        # U+00A0, is no word boundary for shlex but is unusable all the same.
        (
            {"dir": "/srv/lsquic", "name": " ./bin/custom "},
            "/srv/lsquic/bin/http_{role}",
            "/srv/lsquic",
            ["binary.name"],
        ),
        (
            {"dir": "/srv/my lsquic", "name": "./bin/custom"},
            "/opt/lsquic/bin/custom",
            "/opt/lsquic",
            ["binary.dir"],
        ),
        (
            {"dir": "/srv/lsquic", "name": "./bin/custom\xa0"},
            "/srv/lsquic/bin/http_{role}",
            "/srv/lsquic",
            ["binary.name"],
        ),
    ],
    ids=[
        "blank-name",
        "blank-dir",
        "number-dir",
        "boolean-name",
        "text-binary",
        "list-binary",
        "mapping-name",
        "list-dir",
        "none-binary",
        "int-binary",
        "true-binary",
        "tab-name",
        "newline-dir",
        "none-name",
        "space-padded-name",
        "spaced-dir",
        "no-break-space-name",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_lsquic_binary_key_takes_the_default_with_a_warning(
    tmp_path, warnings_of, role, binary, command_binary, working_dir, missing
):
    # A binary key is usable only as non-empty text holding no whitespace, and
    # only inside a binary mapping, as mvfst reads its own.
    command, warnings = _render_with_binary(tmp_path, warnings_of, role, binary)

    assert command["command_binary"] == command_binary.format(role=role)
    assert command["working_dir"] == working_dir
    assert len(warnings) == len(missing)
    for warning, key in zip(warnings, missing):
        assert f"no usable {key} " in warning
        assert f"lsquic_{role}" in warning


@pytest.mark.parametrize("version", ["rfc9000", None])
@pytest.mark.parametrize("role", ["server", "client"])
def test_the_lsquic_role_blocks_render_without_a_warning(
    tmp_path, warnings_of, role, version
):
    """Guard against over-warning: complete role blocks log no warning.

    The rfc9000 version config's blocks, and the defaults used without a
    version config, render with no warning. The test also passes without the
    per-key binary fill, so it does not show that the fill warns; the binary
    block tests above do.
    """
    manager = build(tmp_path, "lsquic", "lsquic", version=version)[f"lsquic_{role}"]
    if version is None:
        manager.service_config_to_test.implementation.version_config = {}
    warnings = warnings_of(manager)

    manager.generate_run_command()

    assert warnings == []


@pytest.mark.parametrize(
    ("role", "table", "expected"),
    [
        (
            "server",
            SERVER_OPTIONS,
            [
                ("-s", "0.0.0.0:4443"),
                ("-c", "servername,/opt/certs/cert.pem,/opt/certs/key.pem"),
                ("-Q", "hq-interop"),
                ("-r", "/var/www"),
            ],
        ),
        (
            "client",
            CLIENT_OPTIONS,
            [
                ("-s", "lsquic_server:4443"),
                ("-H", "servername"),
                ("-Q", "hq-interop"),
                ("-p", "/"),
                ("-M", "GET"),
            ],
        ),
    ],
    ids=["server", "client"],
)
def test_a_null_lsquic_additional_parameters_renders_no_argument(
    tmp_path, role, table, expected
):
    manager = build(tmp_path, "lsquic", "lsquic")[f"lsquic_{role}"]
    implementation = manager.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    version_config[role]["protocol"]["additional_parameters"] = None
    implementation.version_config = version_config

    args = manager.generate_run_command()["command_args"]

    assert "None" not in shlex.split(args)
    assert options(args, table) == expected


def test_the_debug_level_replaces_an_attached_log_level(tmp_path):
    server = build(tmp_path, "lsquic", "lsquic", server_fields={"debug_level": 6})[
        "lsquic_server"
    ]
    implementation = server.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    version_config["server"]["protocol"]["additional_parameters"] = "-Lnotice"
    implementation.version_config = version_config

    pairs = options(server.generate_run_command()["command_args"], SERVER_OPTIONS)

    assert [pair for pair in pairs if pair[0] == "-L"] == [("-L", "info")]


@pytest.mark.parametrize("binary", ["./bin/custom", ["/srv/lsquic", "./bin/custom"]])
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_lsquic_binary_that_is_not_a_mapping_is_named_in_each_warning(
    tmp_path, warnings_of, role, binary
):
    _, warnings = _render_with_binary(tmp_path, warnings_of, role, binary)

    assert len(warnings) == 2
    for warning in warnings:
        assert f"binary {binary!r} is not a mapping" in warning


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "binary", None),
        lambda block: _drop(block, "binary"),
    ],
    ids=["null-binary", "no-binary"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_lsquic_block_without_a_binary_names_none_in_each_warning(
    tmp_path, warnings_of, role, change
):
    # A missing binary is not a binary that is not a mapping: each warning
    # shows the None found for its key.
    manager = build(tmp_path, "lsquic", "lsquic")[f"lsquic_{role}"]
    _with_lsquic_block(manager, role, change)
    warnings = warnings_of(manager)

    manager.generate_run_command()

    assert len(warnings) == 2
    for warning, key in zip(warnings, ["binary.dir", "binary.name"]):
        assert f"no usable {key} (None);" in warning


def _with_lsquic_block(manager, role, change):
    """Apply ``change`` to a copy of a lsquic manager's version config block."""
    implementation = manager.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    change(version_config[role])
    implementation.version_config = version_config


def test_a_lsquic_peer_runs_the_client_with_the_client_block(tmp_path, warnings_of):
    # lsquic has a server and a client program only: a peer runs the client and
    # reads the version config's client block.
    client = build(tmp_path, "lsquic", "lsquic")["lsquic_client"]
    client.service_config_to_test.protocol.role = ProtocolRole.PEER
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert command["command_binary"] == "/opt/lsquic/bin/http_client"
    pairs = options(command["command_args"], CLIENT_OPTIONS)
    assert pairs[5:] == [("-L", "debug")] + [("-p", "/index.html")] * 5 + [
        ("-4", None),
        ("-r", "20"),
    ]
    assert warnings == []


@pytest.mark.parametrize("level", [None, 6])
@pytest.mark.parametrize("value", [10, 0, False, [], {}, "-L 'debug"])
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_lsquic_additional_parameters_names_the_service_and_the_value(
    tmp_path, role, value, level
):
    # Not text, or text with an unbalanced quote: lsquic refuses it as quant and
    # mvfst do, with or without a configured log level.
    fields = {} if level is None else {"debug_level": level}
    manager = build(tmp_path, "lsquic", "lsquic", **{f"{role}_fields": fields})[
        f"lsquic_{role}"
    ]
    _with_lsquic_block(
        manager,
        role,
        lambda block: _set(block, "protocol.additional_parameters", value),
    )

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"lsquic_{role}" in message
    assert f"{role} additional_parameters {value!r}" in message


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_lsquic_command_override_does_not_spare_a_non_text_additional_parameters(
    tmp_path, role
):
    """Pin the refusal under an override: initialize_commands still raises.

    initialize_commands renders the run command before it puts the service's
    command_override in its place, so a non-text additional_parameters is
    refused even though the override would replace the whole command.
    """
    manager = build(
        tmp_path,
        "lsquic",
        "lsquic",
        **{f"{role}_fields": {"command_override": '"/bin/echo hi"'}},
    )[f"lsquic_{role}"]
    assert manager.service_config_to_test.command_override == "/bin/echo hi"
    _with_lsquic_block(
        manager, role, lambda block: _set(block, "protocol.additional_parameters", 0)
    )

    with pytest.raises(ValueError) as raised:
        manager.initialize_commands()

    assert str(raised.value) == (
        f"lsquic_{role}: the version config's {role} additional_parameters 0 "
        "cannot be split into shell words (not text)"
    )


@pytest.mark.parametrize("value", ["-L debug", ["-L", "debug"], 0])
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_lsquic_protocol_that_is_not_a_mapping_names_the_service_and_the_value(
    tmp_path, role, value
):
    manager = build(tmp_path, "lsquic", "lsquic")[f"lsquic_{role}"]
    _with_lsquic_block(manager, role, lambda block: _set(block, "protocol", value))

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"lsquic_{role}" in message
    assert f"{role} protocol {value!r} is not a mapping" in message


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "protocol", None),
        lambda block: _drop(block, "protocol"),
    ],
    ids=["null-protocol", "no-protocol"],
)
@pytest.mark.parametrize(
    ("role", "table", "expected"),
    [
        ("server", SERVER_OPTIONS, [("-Q", "hq-interop")]),
        ("client", CLIENT_OPTIONS, [("-H", "servername"), ("-Q", "hq-interop")]),
    ],
    ids=["server", "client"],
)
def test_a_lsquic_block_without_a_protocol_takes_the_rfc9000_protocol_with_a_warning(
    tmp_path, warnings_of, role, table, expected, change
):
    # A missing protocol is handled as a missing binary or port is: the rfc9000
    # protocol block applies, its ALPN and, for the client, its SNI, with a
    # warning; it has no additional parameters.
    manager = build(tmp_path, "lsquic", "lsquic")[f"lsquic_{role}"]
    _with_lsquic_block(manager, role, change)
    warnings = warnings_of(manager)

    pairs = options(manager.generate_run_command()["command_args"], table)

    assert [pair for pair in pairs if pair[0] in ("-H", "-Q", "-L")] == expected
    assert len(warnings) == 1
    assert f"lsquic_{role}" in warnings[0]
    assert "no usable protocol (None);" in warnings[0]


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "protocol.alpn", None),
        lambda block: _drop(block, "protocol.alpn"),
    ],
    ids=["null-alpn", "no-alpn"],
)
@pytest.mark.parametrize(
    ("role", "table"),
    [("server", SERVER_OPTIONS), ("client", CLIENT_OPTIONS)],
    ids=["server", "client"],
)
def test_a_lsquic_protocol_without_an_alpn_takes_hq_interop_with_a_warning(
    tmp_path, warnings_of, role, table, change
):
    manager = build(tmp_path, "lsquic", "lsquic")[f"lsquic_{role}"]
    _with_lsquic_block(manager, role, change)
    warnings = warnings_of(manager)

    pairs = options(manager.generate_run_command()["command_args"], table)

    assert [pair for pair in pairs if pair[0] == "-Q"] == [("-Q", "hq-interop")]
    # The rest of the protocol block still applies.
    assert ("-L", "debug") in pairs
    assert len(warnings) == 1
    assert f"lsquic_{role}" in warnings[0]
    assert "no usable protocol.alpn (None);" in warnings[0]


@pytest.mark.parametrize("value", ["hq-interop", ["-Q", "hq-interop"], 5, 0, ""])
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_lsquic_alpn_that_is_not_a_mapping_names_the_service_and_the_value(
    tmp_path, role, value
):
    # The templates read the ALPN's param and value, so an ALPN that is not a
    # mapping would render no -Q at all.
    manager = build(tmp_path, "lsquic", "lsquic")[f"lsquic_{role}"]
    _with_lsquic_block(manager, role, lambda block: _set(block, "protocol.alpn", value))

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"lsquic_{role}" in message
    assert (
        f"the version config's {role} protocol.alpn {value!r} is not a mapping"
    ) in message


@pytest.mark.parametrize("value", ["servername", ["servername"], 5, 0, ""])
def test_a_lsquic_certificates_block_that_is_not_a_mapping_names_the_service(
    tmp_path, value
):
    server = build(tmp_path, "lsquic", "lsquic")["lsquic_server"]
    _with_lsquic_block(
        server, "server", lambda block: _set(block, "certificates", value)
    )

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "lsquic_server" in message
    assert (
        f"the version config's server certificates {value!r} is not a mapping"
    ) in message


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "certificates", None),
        lambda block: _drop(block, "certificates"),
    ],
    ids=["null-certificates", "no-certificates"],
)
def test_a_lsquic_server_block_without_certificates_uses_servername(
    tmp_path, warnings_of, change
):
    server = build(tmp_path, "lsquic", "lsquic")["lsquic_server"]
    _with_lsquic_block(server, "server", change)
    warnings = warnings_of(server)

    pairs = options(server.generate_run_command()["command_args"], SERVER_OPTIONS)

    assert ("-c", "servername,/opt/certs/cert.pem,/opt/certs/key.pem") in pairs
    assert warnings == []


@pytest.mark.parametrize(
    ("change", "found"),
    [
        (lambda block: _set(block, "network", "x"), "network 'x' is not a mapping"),
        (
            lambda block: _set(block, "network", [4443]),
            "network [4443] is not a mapping",
        ),
        (lambda block: _drop(block, "network"), "(None)"),
        (lambda block: _drop(block, "network.port"), "(None)"),
        (lambda block: _set(block, "network.port", None), "(None)"),
        (lambda block: _set(block, "network.port", "quic"), "('quic')"),
        (lambda block: _set(block, "network.port", ""), "('')"),
        (lambda block: _set(block, "network.port", 0), "(0)"),
        (lambda block: _set(block, "network.port", -1), "(-1)"),
        (lambda block: _set(block, "network.port", 65536), "(65536)"),
        (lambda block: _set(block, "network.port", True), "(True)"),
        (lambda block: _set(block, "network.port", "004443"), "('004443')"),
        (lambda block: _set(block, "network.port", "1" * 5000), "('1111"),
    ],
    ids=[
        "text-network",
        "list-network",
        "no-network",
        "no-port",
        "null-port",
        "word-port",
        "empty-port",
        "zero-port",
        "negative-port",
        "port-above-65535",
        "boolean-port",
        "zero-padded-port",
        "over-long-port",
    ],
)
@pytest.mark.parametrize(
    ("role", "table", "address"),
    [
        ("server", SERVER_OPTIONS, "0.0.0.0:4443"),
        ("client", CLIENT_OPTIONS, "lsquic_server:4443"),
    ],
    ids=["server", "client"],
)
def test_an_unusable_lsquic_port_takes_the_default_with_a_warning(
    tmp_path, warnings_of, role, table, address, change, found
):
    manager = build(tmp_path, "lsquic", "lsquic")[f"lsquic_{role}"]
    _with_lsquic_block(manager, role, change)
    warnings = warnings_of(manager)

    args = manager.generate_run_command()["command_args"]

    assert options(args, table)[0] == ("-s", address)
    assert len(warnings) == 1
    assert "no usable network.port " in warnings[0]
    assert f"lsquic_{role}" in warnings[0]
    assert found in warnings[0]


@pytest.mark.parametrize("port", [5443, "5443", "04443"])
def test_a_usable_lsquic_port_renders_without_a_warning(tmp_path, warnings_of, port):
    server = build(tmp_path, "lsquic", "lsquic")["lsquic_server"]
    _with_lsquic_block(
        server, "server", lambda block: _set(block, "network.port", port)
    )
    warnings = warnings_of(server)

    args = server.generate_run_command()["command_args"]

    assert options(args, SERVER_OPTIONS)[0] == ("-s", f"0.0.0.0:{port}")
    assert warnings == []


# --- the unread entries of picoquic's and lsquic's version files ---------------


def _version_file(name, version):
    """Return a QUIC plugin's version file, read."""
    [path] = Path(panther.__file__).parent.glob(
        f"plugins/services/iut/quic/{name}/version_configs/{version}.yaml"
    )
    return yaml.safe_load(path.read_text())


@pytest.mark.parametrize("version", PICOQUIC_VERSIONS)
def test_picoquics_version_files_hold_none_of_the_unread_entries(version):
    settings = _version_file("picoquic", version)
    server, client = settings["server"], settings["client"]

    assert not {"initial_version", "ticket_file"} & set(server)
    assert server["network"] == {"port": 4443}
    assert server["certificates"] == {
        "cert": {"param": "-c", "file": "/opt/certs/cert.pem"},
        "key": {"param": "-k", "file": "/opt/certs/key.pem"},
    }
    assert client["network"] == {"port": 4443, "destination": ""}
    assert "certificates" not in client
    assert client["ticket_file"] == {"param": "-T", "file": "/opt/ticket/ticket.key"}


def test_lsquics_version_file_holds_none_of_the_unread_entries():
    settings = _version_file("lsquic", "rfc9000")
    server, client = settings["server"], settings["client"]

    for block in (server, client):
        assert not {"initial_version", "ticket_file"} & set(block)
    assert server["network"] == {"port": 4443}
    assert server["certificates"] == {"domain": "servername"}
    assert client["network"] == {"port": 4443, "destination": ""}
    assert "certificates" not in client


def _client_with_destination(tmp_path, name, destination, version="rfc9000"):
    """Return a client whose configuration's ``version:`` block names a destination."""
    settings = {"client": {"network": {"destination": destination}}}
    return build(
        tmp_path,
        name,
        name,
        client_fields={"version": json.dumps(settings)},
        version=version,
    )[f"{name}_client"]


@pytest.mark.parametrize(
    ("name", "version"),
    [*(("picoquic", version) for version in PICOQUIC_VERSIONS), ("lsquic", "rfc9000")],
)
@pytest.mark.parametrize(
    ("destination", "host"),
    [
        ("192.0.2.7", "192.0.2.7"),
        ("server.example", "server.example"),
        # lsquic takes no brackets: it cuts its -s at the last colon and reads
        # what stands before it as an address, else as a name.
        ("fd00::7", "fd00::7"),
        ("[fd00::7]", "fd00::7"),
    ],
)
def test_a_clients_destination_takes_the_place_of_its_target(
    tmp_path, warnings_of, name, version, destination, host
):
    for folder in ("without", "with"):
        (tmp_path / folder).mkdir()
    target = f"{name}_server"
    client = build(tmp_path / "without", name, name, version=version)[f"{name}_client"]
    expected = shlex.split(client.generate_run_command()["command_args"])
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    client = _client_with_destination(tmp_path / "with", name, destination, version)
    warnings = warnings_of(client)

    args = shlex.split(client.generate_run_command()["command_args"])

    # Nothing else of the command changes.
    if name == "picoquic":
        assert expected[-2:] == [target, "4443"]
        assert args == [*expected[:-2], host, "4443"]
    else:
        assert expected[:2] == ["-s", f"{target}:4443"]
        assert args == ["-s", f"{host}:4443", *expected[2:]]
    assert client.service_config_to_test.protocol.target == target
    [warning] = warnings
    for text in (f"{name}_client", "network.destination", destination, target):
        assert text in warning


@pytest.mark.parametrize("name", ["picoquic", "lsquic"])
@pytest.mark.parametrize(
    ("destination", "warned"),
    [("", False), (None, False), ("{name}_server", False), ("11.0.0.1", True)],
    ids=["empty", "null", "the-target", "the-value-that-shipped"],
)
def test_a_destination_that_names_nothing_new_leaves_the_target(
    tmp_path, warnings_of, name, destination, warned
):
    if destination:
        destination = destination.format(name=name)
    client = _client_with_destination(tmp_path, name, destination)
    warnings = warnings_of(client)

    args = shlex.split(client.generate_run_command()["command_args"])

    if name == "picoquic":
        assert args[-2:] == ["picoquic_server", "4443"]
    else:
        assert args[:2] == ["-s", "lsquic_server:4443"]
    assert len(warnings) == warned
    for warning in warnings:
        for text in (f"{name}_client", "'11.0.0.1' is ignored", f"{name}_server"):
            assert text in warning


@pytest.mark.parametrize("name", ["picoquic", "lsquic"])
@pytest.mark.parametrize(
    "destination",
    [
        *("192.0.2.7:4443", "a b", "a/b", "$HOST", "`id`", "a;b", "a'b", "-h"),
        *("fe80::1%eth0", "[fd00::7", 7, ["192.0.2.7"], {"value": "192.0.2.7"}),
    ],
)
def test_an_unusable_destination_names_the_service_and_the_value(
    tmp_path, name, destination
):
    client = _client_with_destination(tmp_path, name, destination)

    with pytest.raises(ValueError) as refusal:
        client.generate_run_command()

    assert f"{name}_client" in str(refusal.value)
    assert f"network.destination {destination!r}" in str(refusal.value)


# Entries that left the version files, each with a value of a user's own.
_LEFT = {
    "initial_version": "ff00001d",
    "network": {"destination": "192.0.2.7"},
    "certificates": {
        "cert": {"param": "-C", "file": "/srv/c.pem", "local_file": "/srv/c.pem"},
        "key": {"param": "-K", "file": "/srv/k.pem", "local_file": "/srv/k.pem"},
    },
    "ticket_file": {"param": "-T", "file": "/srv/t", "local_file": "/srv/t"},
}


@pytest.mark.parametrize(
    ("name", "role", "left"),
    [
        (
            "picoquic",
            "server",
            {
                **_LEFT,
                "certificates": {
                    "cert": {"local_file": "/srv/c.pem"},
                    "key": {"local_file": "/srv/k.pem"},
                },
            },
        ),
        (
            "picoquic",
            "client",
            {
                "certificates": _LEFT["certificates"],
                "ticket_file": {"local_file": "/srv/t"},
            },
        ),
        (
            "lsquic",
            "server",
            {
                **_LEFT,
                "network": {
                    "destination": "192.0.2.7",
                    "interface": {"param": "-i", "value": "eth0"},
                },
            },
        ),
        (
            "lsquic",
            "client",
            {**_LEFT, "network": {"interface": {"param": "-i", "value": "eth0"}}},
        ),
    ],
)
def test_an_entry_that_left_the_version_files_still_loads_and_does_nothing(
    tmp_path, warnings_of, name, role, left
):
    for folder in ("without", "with"):
        (tmp_path / folder).mkdir()
    manager = build(tmp_path / "without", name, name)[f"{name}_{role}"]
    expected = manager.generate_run_command()
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    fields = {"version": json.dumps({role: left})}
    manager = build(tmp_path / "with", name, name, **{f"{role}_fields": fields})[
        f"{name}_{role}"
    ]
    warnings = warnings_of(manager)

    assert manager.generate_run_command() == expected
    assert warnings == []


# --- quant ---------------------------------------------------------------------

QUANT_SERVER_ARGS = [
    ("-i", "eth0"),
    ("-p", "4443"),
    ("-c", "/opt/certs/cert.pem"),
    ("-k", "/opt/certs/key.pem"),
    ("-d", "/var/www"),
    ("-q", "/app/logs/artifacts"),
    ("-v", "5"),
]
QUANT_CLIENT_ARGS = [("-i", "eth0"), ("-e", "0x00000001"), ("-c", "false")]


def test_the_quant_server_listens_on_its_port_with_its_certificate(tmp_path):
    server = build(tmp_path, "quant", "quant")["quant_server"]

    command = server.generate_run_command()

    assert command["command_binary"] == "/opt/quant/bin/server"
    assert command["working_dir"] == "/opt/quant/"
    assert command["environment"] == {}
    pairs, rest = quant_options(command["command_args"], QUANT_SERVER_OPTIONS)
    assert pairs == QUANT_SERVER_ARGS + [("-x", "1000"), ("-o", ""), ("-t", "3600")]
    assert rest == []
    assert server.initialize_commands()["run_cmd"] == command


def test_the_quant_client_requests_a_url_on_the_server(tmp_path):
    client = build(tmp_path, "quant", "quant")["quant_client"]

    command = client.generate_run_command()

    assert command["command_binary"] == "/opt/quant/bin/client"
    assert command["working_dir"] == "/opt/quant/"
    pairs, urls = quant_options(command["command_args"], QUANT_CLIENT_OPTIONS)
    assert pairs == QUANT_CLIENT_ARGS + [("-r", "10"), ("-t", "3600")]
    assert urls == ["https://quant_server:4443/index.html"]
    assert client.initialize_commands()["run_cmd"] == command


def test_the_quant_server_writes_its_qlog_into_the_artifacts_directory(tmp_path):
    # quant's -q takes the directory its qlogs go to; the artifacts/*.qlog
    # output pattern collects them from there. The client block has no qlog.
    managers = build(tmp_path, "quant", "quant")

    server_pairs, _ = quant_options(
        managers["quant_server"].generate_run_command()["command_args"],
        QUANT_SERVER_OPTIONS,
    )
    client_pairs, _ = quant_options(
        managers["quant_client"].generate_run_command()["command_args"],
        QUANT_CLIENT_OPTIONS,
    )

    assert [pair for pair in server_pairs if pair[0] == "-q"] == [
        ("-q", "/app/logs/artifacts")
    ]
    assert [pair for pair in client_pairs if pair[0] == "-q"] == []
    client_logging = managers["quant_client"].service_config_to_test.version.client[
        "logging"
    ]
    assert "qlog" not in client_logging


def test_the_quant_root_and_request_path_feed_the_command(tmp_path):
    managers = build(
        tmp_path,
        "quant",
        "quant",
        server_fields={"server_root": "/srv/www"},
        client_fields={"request_path": "data/file.bin"},
    )

    server_pairs, _ = quant_options(
        managers["quant_server"].generate_run_command()["command_args"],
        QUANT_SERVER_OPTIONS,
    )
    _, urls = quant_options(
        managers["quant_client"].generate_run_command()["command_args"],
        QUANT_CLIENT_OPTIONS,
    )

    assert [pair for pair in server_pairs if pair[0] == "-d"] == [("-d", "/srv/www")]
    assert urls == ["https://quant_server:4443/data/file.bin"]


def test_quant_without_its_version_renders_the_rfc9000_command(tmp_path):
    # Without protocol.version, quant runs rfc9000, QUIC's default version.
    (tmp_path / "rfc9000").mkdir()
    (tmp_path / "other").mkdir()
    expected = build(tmp_path / "rfc9000", "quant", "quant")
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    managers = build(tmp_path / "other", "quant", "quant", version=None)

    for name in ("quant_server", "quant_client"):
        command = managers[name].generate_run_command()
        assert command == expected[name].generate_run_command(), name
        assert command["command_binary"] == "/opt/quant/bin/" + name.split("_")[1]


@pytest.mark.parametrize("role", ["server", "client"])
def test_without_a_role_block_quant_uses_the_rfc9000_defaults(tmp_path, role):
    manager = build(tmp_path, "quant", "quant")[f"quant_{role}"]
    setattr(manager.service_config_to_test.version, role, {})

    command = manager.generate_run_command()

    assert command["command_binary"] == f"/opt/quant/bin/{role}"
    assert command["working_dir"] == "/opt/quant/"
    if role == "server":
        pairs, rest = quant_options(command["command_args"], QUANT_SERVER_OPTIONS)
        assert (pairs, rest) == (QUANT_SERVER_ARGS, [])
    else:
        pairs, urls = quant_options(command["command_args"], QUANT_CLIENT_OPTIONS)
        assert pairs == QUANT_CLIENT_ARGS
        assert urls == ["https://quant_server:4443/index.html"]
    assert manager.initialize_commands()["run_cmd"] == command


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_quant_fallback_blocks_render_the_rfc9000_version_configs_command(
    tmp_path, role
):
    # The fallback role blocks copy the rfc9000 version config's binary,
    # interface, port, certificates, server qlog directory, client QUIC version
    # and client root certificate by hand. With the version config's own
    # additional parameters left out, which the fallback does not copy, both
    # render one command.
    manager = build(tmp_path, "quant", "quant")[f"quant_{role}"]
    version = manager.service_config_to_test.version
    block = copy.deepcopy(getattr(version, role))
    del block["protocol"]["additional_parameters"]
    setattr(version, role, block)
    from_the_version_config = manager.generate_run_command()

    setattr(version, role, {})

    assert manager.generate_run_command() == from_the_version_config


def test_a_quant_role_block_without_a_binary_uses_the_default_binary(tmp_path):
    server = build(tmp_path, "quant", "quant")["quant_server"]
    version = server.service_config_to_test.version
    block = copy.deepcopy(version.server)
    del block["binary"]
    version.server = block

    command = server.generate_run_command()

    assert command["command_binary"] == "/opt/quant/bin/server"
    assert command["working_dir"] == "/opt/quant/"
    # The rest of the block still applies.
    pairs, _ = quant_options(command["command_args"], QUANT_SERVER_OPTIONS)
    assert pairs[-3:] == [("-x", "1000"), ("-o", ""), ("-t", "3600")]


class WarningRecorder(logging.Handler):
    """Keeps the messages of the WARNING records a logger handles."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture
def warnings_of():
    """Return a function that records a manager's warnings, until the test ends."""
    attached = []

    def record(manager):
        recorder = WarningRecorder()
        manager.logger.addHandler(recorder)
        attached.append((manager.logger, recorder))
        return recorder.messages

    yield record
    for logger, recorder in attached:
        logger.removeHandler(recorder)


@pytest.fixture
def warnings_of_every_logger(monkeypatch):
    """Return a function that records every logger's warnings, until the test ends.

    Once called, it keeps each record at WARNING or above that reaches any
    logger's ``logging.Logger.handle`` from the test's own thread, as
    "<logger name> <level>: <message>", and returns the list it fills. The
    record is taken before the logger's filters and handlers are applied,
    so a logger that does not propagate to the root, or one whose filter
    drops the record, is seen too. A record whose message cannot be
    formatted is kept as its format and arguments, without raising into
    the code that logged it. Not seen: a record its logger's level or
    ``disabled`` flag drops (``isEnabledFor`` stops it before ``handle``),
    every record while ``logging.disable`` covers its level, and records of
    other threads, a warning the code under test logs from a thread of its
    own included (building and rendering the managers start no thread
    today).
    """
    messages = []
    handle = logging.Logger.handle
    test_thread = threading.get_ident()

    def keep_and_handle(logger, record):
        if record.levelno >= logging.WARNING and record.thread == test_thread:
            try:
                message = record.getMessage()
            except Exception:
                message = f"{record.msg!r} % {record.args!r}"
            messages.append(f"{record.name} {record.levelname}: {message}")
        return handle(logger, record)

    def record():
        monkeypatch.setattr(logging.Logger, "handle", keep_and_handle)
        return messages

    return record


def test_the_any_logger_recorder_keeps_its_threads_warnings_without_raising(
    warnings_of_every_logger, monkeypatch
):
    # A logger of its own, with a handler that formats nothing, so that the
    # malformed record below reaches no handler that would report it.
    logger = logging.getLogger("test-any-logger-recorder")
    monkeypatch.setattr(logger, "propagate", False)
    handler = logging.NullHandler()
    logger.addHandler(handler)
    try:
        kept = warnings_of_every_logger()
        worker = threading.Thread(target=logger.warning, args=("other thread",))
        worker.start()
        worker.join()
        logger.info("below warning")
        logger.warning("this thread")
        logger.warning("%d apples", "x")
    finally:
        logger.removeHandler(handler)

    assert kept == [
        "test-any-logger-recorder WARNING: this thread",
        "test-any-logger-recorder WARNING: '%d apples' % ('x',)",
    ]


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_rfc9000_quant_blocks_render_without_a_warning(tmp_path, warnings_of, role):
    manager = build(tmp_path, "quant", "quant")[f"quant_{role}"]
    warnings = warnings_of(manager)

    manager.generate_run_command()

    assert warnings == []


def _drop(block, path):
    """Remove the dotted ``path`` from a role block."""
    *parents, last = path.split(".")
    for part in parents:
        block = block[part]
    del block[last]


def _set(block, path, value):
    """Set the dotted ``path`` of a role block to ``value``."""
    *parents, last = path.split(".")
    for part in parents:
        block = block[part]
    block[last] = value


@pytest.mark.parametrize(
    ("change", "keys"),
    [
        (
            lambda block: _set(block, "network", {}),
            ["network.interface", "network.port"],
        ),
        (lambda block: _drop(block, "network.interface"), ["network.interface"]),
        (
            lambda block: _set(block, "network.interface.value", ""),
            ["network.interface"],
        ),
        (
            lambda block: _set(block, "network.interface.value", "  "),
            ["network.interface"],
        ),
        (
            lambda block: _set(block, "network.interface.param", " "),
            ["network.interface"],
        ),
        (lambda block: _set(block, "network.port", None), ["network.port"]),
        (lambda block: _drop(block, "network.port"), ["network.port"]),
        (lambda block: _set(block, "network.port", ""), ["network.port"]),
        (lambda block: _set(block, "network.port", "  "), ["network.port"]),
        (
            lambda block: _drop(block, "certificates"),
            ["certificates.cert", "certificates.key"],
        ),
        (lambda block: _set(block, "certificates.key", None), ["certificates.key"]),
        (
            lambda block: _set(block, "certificates.cert.file", ""),
            ["certificates.cert"],
        ),
    ],
    ids=[
        "network-empty",
        "no-interface",
        "empty-interface-value",
        "blank-interface-value",
        "blank-interface-param",
        "null-port",
        "no-port",
        "empty-port",
        "blank-port",
        "no-certificates",
        "null-key",
        "empty-cert-file",
    ],
)
def test_a_partial_quant_server_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, keys
):
    server = build(tmp_path, "quant", "quant")["quant_server"]
    version = server.service_config_to_test.version
    block = copy.deepcopy(version.server)
    change(block)
    version.server = block
    warnings = warnings_of(server)

    command = server.generate_run_command()

    pairs, rest = quant_options(command["command_args"], QUANT_SERVER_OPTIONS)
    assert pairs == QUANT_SERVER_ARGS + [("-x", "1000"), ("-o", ""), ("-t", "3600")]
    assert rest == []
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert "quant_server" in message


@pytest.mark.parametrize(
    ("change", "key"),
    [
        (lambda block: _drop(block, "network.interface"), "network.interface"),
        (lambda block: _set(block, "network.port", None), "network.port"),
        (lambda block: _set(block, "network.port", ""), "network.port"),
        (
            lambda block: _set(block, "network.interface.value", " "),
            "network.interface",
        ),
    ],
    ids=["no-interface", "null-port", "empty-port", "blank-interface-value"],
)
def test_a_partial_quant_client_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, key
):
    client = build(tmp_path, "quant", "quant")["quant_client"]
    version = client.service_config_to_test.version
    block = copy.deepcopy(version.client)
    change(block)
    version.client = block
    warnings = warnings_of(client)

    command = client.generate_run_command()

    pairs, urls = quant_options(command["command_args"], QUANT_CLIENT_OPTIONS)
    assert pairs == QUANT_CLIENT_ARGS + [("-r", "10"), ("-t", "3600")]
    assert urls == ["https://quant_server:4443/index.html"]
    assert len(warnings) == 1
    assert f"no usable {key} " in warnings[0]


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "logging.qlog.dir", ""),
        lambda block: _set(block, "logging.qlog.dir", "  "),
        lambda block: _set(block, "logging.qlog.param", " "),
        lambda block: _drop(block, "logging.qlog.dir"),
        lambda block: _set(
            block,
            "logging.qlog",
            {"param": "-q", "path": "/app/logs/artifacts/server.qlog"},
        ),
        lambda block: _set(block, "logging.qlog.dir", 5),
        lambda block: _set(block, "logging.qlog", None),
        lambda block: _set(block, "logging.qlog", "-q /app/logs/artifacts"),
        lambda block: _drop(block, "logging.qlog"),
        lambda block: _drop(block, "logging"),
        lambda block: _set(block, "logging", None),
    ],
    ids=[
        "empty-dir",
        "blank-dir",
        "blank-param",
        "no-dir",
        "file-path-form",
        "non-text-dir",
        "null-qlog",
        "text-qlog",
        "no-qlog",
        "no-logging",
        "null-logging",
    ],
)
def test_an_unusable_quant_server_qlog_passes_no_q_and_takes_no_default(
    tmp_path, warnings_of, warnings_of_every_logger, change
):
    # A qlog block is used only with both its param and its dir set to text
    # that is not blank; otherwise the server passes no -q, and the rfc9000
    # default's qlog is not taken in its place. No logger warns about it,
    # the manager's or any other.
    server = build(tmp_path, "quant", "quant")["quant_server"]
    version = server.service_config_to_test.version
    block = copy.deepcopy(version.server)
    change(block)
    version.server = block
    warnings = warnings_of(server)
    warnings_of_any_logger = warnings_of_every_logger()

    command = server.generate_run_command()

    pairs, rest = quant_options(command["command_args"], QUANT_SERVER_OPTIONS)
    assert [pair for pair in pairs if pair[0] == "-q"] == []
    assert rest == []
    assert warnings == []
    assert warnings_of_any_logger == []


def test_a_quant_server_qlog_reaches_its_template_as_its_param_and_dir_only(
    tmp_path, monkeypatch
):
    # The server's template gets a new mapping of the qlog's option and
    # directory: a key the block's qlog adds is not passed on, and the
    # block's own mapping is left as written.
    server = build(tmp_path, "quant", "quant")["quant_server"]
    version = server.service_config_to_test.version
    block = copy.deepcopy(version.server)
    qlog = {"param": "-q", "dir": "/app/logs/artifacts", "path": 5}
    _set(block, "logging.qlog", qlog)
    version.server = block
    rendered = []
    render_commands = server.render_commands

    def keep_params(params, template_name, **kwargs):
        rendered.append(params)
        return render_commands(params=params, template_name=template_name, **kwargs)

    monkeypatch.setattr(server, "render_commands", keep_params)

    server.generate_run_command()

    assert [params["qlog"] for params in rendered] == [
        {"param": "-q", "dir": "/app/logs/artifacts"}
    ]
    assert qlog == {"param": "-q", "dir": "/app/logs/artifacts", "path": 5}


def test_an_unsplittable_additional_parameters_names_the_service_and_the_value(
    tmp_path,
):
    server = build(tmp_path, "quant", "quant")["quant_server"]
    version = server.service_config_to_test.version
    block = copy.deepcopy(version.server)
    block["protocol"]["additional_parameters"] = "-q 'x"
    version.server = block

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "quant_server" in message
    assert "additional_parameters" in message
    assert repr("-q 'x") in message


@pytest.mark.parametrize("value", [10, ["-x", "1000"], 0, False, [], {}])
def test_an_additional_parameters_that_is_not_text_names_the_service_and_the_value(
    tmp_path, value
):
    server = build(tmp_path, "quant", "quant")["quant_server"]
    version = server.service_config_to_test.version
    block = copy.deepcopy(version.server)
    block["protocol"]["additional_parameters"] = value
    version.server = block

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "quant_server" in message
    assert "server additional_parameters" in message
    assert repr(value) in message


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quant_command_override_does_not_spare_a_non_text_additional_parameters(
    tmp_path, role
):
    """Pin the refusal under an override: initialize_commands still raises.

    initialize_commands renders the run command before it puts the service's
    command_override in its place, so a non-text additional_parameters is
    refused even though the override would replace the whole command.
    """
    manager = build(
        tmp_path,
        "quant",
        "quant",
        **{f"{role}_fields": {"command_override": '"/bin/echo hi"'}},
    )[f"quant_{role}"]
    assert manager.service_config_to_test.command_override == "/bin/echo hi"
    version = manager.service_config_to_test.version
    block = copy.deepcopy(getattr(version, role))
    _set(block, "protocol.additional_parameters", 0)
    setattr(version, role, block)

    with pytest.raises(ValueError) as raised:
        manager.initialize_commands()

    assert str(raised.value) == (
        f"quant_{role}: the version config's {role} additional_parameters 0 "
        "cannot be split into shell words (not text)"
    )


@pytest.mark.parametrize("value", ["-x 1000", ["-x", "1000"], 0, "", []])
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quant_protocol_that_is_not_a_mapping_names_the_service_and_the_value(
    tmp_path, role, value
):
    manager = build(tmp_path, "quant", "quant")[f"quant_{role}"]
    version = manager.service_config_to_test.version
    block = copy.deepcopy(getattr(version, role))
    _set(block, "protocol", value)
    setattr(version, role, block)

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"quant_{role}" in message
    assert f"the version config's {role} protocol {value!r} is not a mapping" in (
        message
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "protocol", None),
        lambda block: _drop(block, "protocol"),
    ],
    ids=["null-protocol", "no-protocol"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quant_block_without_a_protocol_passes_no_additional_parameters(
    tmp_path, warnings_of, role, change
):
    # The rfc9000 default blocks have no protocol either: a block without one
    # renders the fallback's command, without a warning.
    manager = build(tmp_path, "quant", "quant")[f"quant_{role}"]
    version = manager.service_config_to_test.version
    block = copy.deepcopy(getattr(version, role))
    change(block)
    setattr(version, role, block)
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    if role == "server":
        pairs, rest = quant_options(command["command_args"], QUANT_SERVER_OPTIONS)
        assert (pairs, rest) == (QUANT_SERVER_ARGS, [])
    else:
        pairs, urls = quant_options(command["command_args"], QUANT_CLIENT_OPTIONS)
        assert pairs == QUANT_CLIENT_ARGS
        assert urls == ["https://quant_server:4443/index.html"]
    assert warnings == []


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("binary.dir", 5),
        ("binary.dir", ["/opt/quant/"]),
        ("binary.dir", 0),
        ("binary.name", True),
        ("binary.name", {"path": "bin/server"}),
        ("binary.name", False),
    ],
    ids=[
        "number-dir",
        "list-dir",
        "zero-dir",
        "boolean-name",
        "mapping-name",
        "false-name",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quant_binary_piece_that_is_not_text_names_the_service_the_key_and_the_value(
    tmp_path, role, path, value
):
    # A missing, empty or whitespace-only piece takes the default instead (see
    # the blank-piece test).
    manager = build(tmp_path, "quant", "quant")[f"quant_{role}"]
    version = manager.service_config_to_test.version
    block = copy.deepcopy(getattr(version, role))
    _set(block, path, value)
    setattr(version, role, block)

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"quant_{role}" in message
    assert f"the version config's {role} {path} {value!r} is not text" in message


@pytest.mark.parametrize(
    "change",
    [
        lambda block: _set(block, "binary.name", "   "),
        lambda block: _set(block, "binary.dir", ""),
        lambda block: _set(block, "binary.dir", " "),
    ],
    ids=["blank-name", "empty-dir", "blank-dir"],
)
def test_a_quant_block_with_a_blank_binary_piece_uses_the_default_binary(
    tmp_path, warnings_of, change
):
    server = build(tmp_path, "quant", "quant")["quant_server"]
    version = server.service_config_to_test.version
    block = copy.deepcopy(version.server)
    change(block)
    version.server = block
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert command["command_binary"] == "/opt/quant/bin/server"
    assert command["working_dir"] == "/opt/quant/"
    assert len(warnings) == 1
    assert "no usable binary " in warnings[0]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("binary.dir", "/opt/qu'ant/"),
        ("binary.name", 'bin/"server"'),
        ("network.interface.value", "eth'0"),
        ("network.interface.param", '"-i"'),
        ("network.port", "44'43"),
        ("certificates.cert.file", "/opt/certs/c'ert.pem"),
        ("certificates.key.file", '/opt/certs/"key".pem'),
        ("certificates.key.param", "-'k"),
        ("logging.qlog.dir", "/app/logs/art'ifacts"),
        ("logging.qlog.param", '"-q"'),
    ],
)
def test_a_quote_in_a_quant_server_value_names_the_service_the_key_and_the_value(
    tmp_path, path, value
):
    # Unbalanced, shlex's bare 'No closing quotation' would name nothing;
    # balanced, the quotes would vanish from the value without a word.
    server = build(tmp_path, "quant", "quant")["quant_server"]
    version = server.service_config_to_test.version
    block = copy.deepcopy(version.server)
    _set(block, path, value)
    version.server = block

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "quant_server" in message
    assert f"the version config's server {path} {value!r}" in message
    assert "quote" in message


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("initial_version", "0x0'1"),
        ("network.interface.value", '"eth0"'),
        ("binary.name", "bin/cl'ient"),
    ],
)
def test_a_quote_in_a_quant_client_value_names_the_service_the_key_and_the_value(
    tmp_path, path, value
):
    client = build(tmp_path, "quant", "quant")["quant_client"]
    version = client.service_config_to_test.version
    block = copy.deepcopy(version.client)
    _set(block, path, value)
    version.client = block

    with pytest.raises(ValueError) as raised:
        client.generate_run_command()

    message = str(raised.value)
    assert "quant_client" in message
    assert f"the version config's client {path} {value!r}" in message


def test_a_quote_in_the_quant_clients_target_names_the_target(tmp_path):
    client = build(tmp_path, "quant", "quant")["quant_client"]
    target = "quant'server"
    client.service_config_to_test.protocol.target = target

    with pytest.raises(ValueError) as raised:
        client.generate_run_command()

    message = str(raised.value)
    assert "quant_client" in message
    assert f"protocol.target {target!r}" in message


@pytest.mark.parametrize(
    ("path", "value", "char"),
    [
        ("binary.dir", "/opt/qu ant/", " "),
        ("binary.dir", "\t/opt/quant/", "\t"),
        ("binary.name", " bin/{role} ", " "),
        ("binary.name", "bin/{role}\t-x", "\t"),
        ("binary.dir", "/opt/quant\xa0/", "\xa0"),
    ],
    ids=[
        "spaced-dir",
        "tab-led-dir",
        "space-padded-name",
        "tabbed-name",
        "no-break-space-dir",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_whitespace_in_a_quant_binary_piece_names_the_service_the_key_and_the_value(
    tmp_path, role, path, value, char
):
    # The binary's path is rendered unquoted and split into shell words, so a
    # space, a tab, a carriage return or a line feed would split it into a path
    # and arguments; any other whitespace, such as U+00A0, is no word boundary
    # for shlex but is refused with them, so the message says only that the
    # path may not hold it. A piece that is whitespace only takes the default
    # instead (see the blank-piece test).
    value = value.format(role=role)
    manager = build(tmp_path, "quant", "quant")[f"quant_{role}"]
    version = manager.service_config_to_test.version
    block = copy.deepcopy(getattr(version, role))
    _set(block, path, value)
    setattr(version, role, block)

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"quant_{role}" in message
    assert (
        f"the version config's {role} {path} {value!r} holds {char!r}, a "
        "whitespace character quant's binary path may not hold"
    ) in message
    assert "split" not in message


@pytest.mark.parametrize("char", list("'\"`$()&;|<>\\*") + [" ", "\t"])
@pytest.mark.parametrize(
    ("role", "key"), [("server", "server_root"), ("client", "request_path")]
)
def test_a_shell_character_in_the_quant_root_or_request_path_is_refused(
    tmp_path, role, key, char
):
    # The run command shell-quotes each argument and PANTHER's entrypoint keeps
    # that quoting for bash -c, but it still expands a $ when it assigns the
    # command, even inside the quotes; quant refuses all these characters when
    # it renders the command.
    value = f"/srv/a{char}b"
    manager = build(
        tmp_path, "quant", "quant", **{f"{role}_fields": {key: json.dumps(value)}}
    )[f"quant_{role}"]

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"quant_{role}" in message
    assert (
        f"{key} {value!r} holds {char!r}; PANTHER refuses whitespace and any of "
        f"' \" ` $ ( ) & ; | < > * \\ in {key}"
    ) in message


@pytest.mark.parametrize(
    ("root", "char"),
    [
        ("/srv/a?b", "?"),
        ("/srv/a[b", "["),
        ("/srv/a]b", "]"),
        ("/srv/a{b,c}", "{"),
        ("/srv/a{b", "{"),
        ("/srv/a}b", "}"),
    ],
)
def test_a_glob_or_brace_character_in_the_quant_root_is_refused(tmp_path, root, char):
    # The root is passed as it stands, and quant refuses a glob or brace
    # character in it, though its quoting keeps bash -c from expanding one; the
    # request path is percent-encoded. The root is read left to right, and the
    # message names the first such character.
    manager = build(
        tmp_path, "quant", "quant", server_fields={"server_root": json.dumps(root)}
    )["quant_server"]

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert "quant_server" in message
    assert (
        f"server_root {root!r} holds {char!r}; PANTHER refuses a glob or brace "
        "character (? [ ] { }) in quant's server root"
    ) in message


@pytest.mark.parametrize(
    "root", ["~/www", "#/www", "www=~/site", "a=~", "x=/a:~/b", "-v", "srv/www"]
)
def test_a_quant_root_that_is_not_absolute_is_refused(tmp_path, root):
    # Unquoted, bash expands a leading ~, a ~ after the = or : of a NAME=value
    # word, and reads a leading # as a comment; the root is quoted, but quant
    # still refuses these. A root starting with '-' would be read as the next
    # option. A root that starts with '/' is none of these.
    manager = build(
        tmp_path, "quant", "quant", server_fields={"server_root": json.dumps(root)}
    )["quant_server"]

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert "quant_server" in message
    assert f"server_root {root!r} is not an absolute path" in message


@pytest.mark.parametrize("root", ["/srv/x#y", "/srv/~u"])
def test_a_later_hash_or_tilde_in_the_quant_root_renders_unchanged(tmp_path, root):
    # bash reads neither a '#' inside a word nor a '~' after a '/' as syntax.
    server = build(
        tmp_path, "quant", "quant", server_fields={"server_root": json.dumps(root)}
    )["quant_server"]

    pairs, _ = quant_options(
        server.generate_run_command()["command_args"], QUANT_SERVER_OPTIONS
    )

    assert [pair for pair in pairs if pair[0] == "-d"] == [("-d", root)]


@pytest.mark.parametrize("root", ['""', "null", '"  "'], ids=["empty", "null", "blank"])
def test_an_unfilled_quant_root_falls_back_to_var_www(tmp_path, root):
    server = build(tmp_path, "quant", "quant", server_fields={"server_root": root})[
        "quant_server"
    ]

    pairs, _ = quant_options(
        server.generate_run_command()["command_args"], QUANT_SERVER_OPTIONS
    )

    assert [pair for pair in pairs if pair[0] == "-d"] == [("-d", "/var/www")]


def test_a_plain_quant_root_and_request_path_render_unchanged(tmp_path):
    managers = build(
        tmp_path,
        "quant",
        "quant",
        server_fields={"server_root": "/srv/www-1.0_x"},
        client_fields={"request_path": "/a:b@c/d!ef+g,h=i"},
    )

    server_pairs, _ = quant_options(
        managers["quant_server"].generate_run_command()["command_args"],
        QUANT_SERVER_OPTIONS,
    )
    _, urls = quant_options(
        managers["quant_client"].generate_run_command()["command_args"],
        QUANT_CLIENT_OPTIONS,
    )

    assert ("-d", "/srv/www-1.0_x") in server_pairs
    assert urls == ["https://quant_server:4443/a:b@c/d!ef+g,h=i"]


def test_a_quant_client_block_without_a_quic_version_passes_no_version(
    tmp_path, warnings_of
):
    # The QUIC version is not taken from the defaults piece by piece.
    client = build(tmp_path, "quant", "quant")["quant_client"]
    version = client.service_config_to_test.version
    block = copy.deepcopy(version.client)
    del block["initial_version"]
    version.client = block
    warnings = warnings_of(client)

    command = client.generate_run_command()

    pairs, urls = quant_options(command["command_args"], QUANT_CLIENT_OPTIONS)
    assert pairs == [("-i", "eth0"), ("-c", "false"), ("-r", "10"), ("-t", "3600")]
    assert urls == ["https://quant_server:4443/index.html"]
    assert warnings == []


def test_a_quant_peer_runs_the_client_with_the_client_block(tmp_path):
    # quant has a server and a client program only: a peer runs the client.
    client = build(tmp_path, "quant", "quant")["quant_client"]
    client.service_config_to_test.protocol.role = ProtocolRole.PEER

    command = client.generate_run_command()

    assert command["command_binary"] == "/opt/quant/bin/client"
    pairs, urls = quant_options(command["command_args"], QUANT_CLIENT_OPTIONS)
    assert pairs == QUANT_CLIENT_ARGS + [("-r", "10"), ("-t", "3600")]
    assert urls == ["https://quant_server:4443/index.html"]


def _quant_with_version(tmp_path, role, settings):
    """Return a quant role's manager whose configuration has a ``version:`` block."""
    fields = {"version": json.dumps({role: settings})}
    return build(tmp_path, "quant", "quant", **{f"{role}_fields": fields})[
        f"quant_{role}"
    ]


def test_the_quant_version_file_holds_only_the_entries_quant_can_use(tmp_path):
    # Each value ships so that no server's command names it, and the client's
    # check of the server's certificate, which no list holds, is off.
    managers = build(tmp_path, "quant", "quant")
    server = managers["quant_server"].service_config_to_test.version.server
    client = managers["quant_client"].service_config_to_test.version.client

    assert set(server["protocol"]) == {"additional_parameters"}
    assert set(server["network"]) == {"interface", "port"}
    assert server["certificates"] == {
        "cert": {"param": "-c", "file": "/opt/certs/cert.pem", "local_file": ""},
        "key": {"param": "-k", "file": "/opt/certs/key.pem", "local_file": ""},
    }
    assert not {"initial_version", "ticket_file"} & set(server)
    assert client["protocol"]["alpn"] == {"value": ""}
    assert client["network"]["destination"] == {"value": ""}
    assert client["certificates"] == {"root_cert": {"param": "-c", "file": "false"}}
    assert client["ticket_file"] == {"param": "-s", "file": ""}


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"protocol": {"alpn": {"value": "h3"}}}, ["-3", "-c", "false"]),
        ({"protocol": {"alpn": {"value": "hq-interop"}}}, ["-c", "false"]),
        (
            {"ticket_file": {"file": "/opt/ticket/quant.session"}},
            ["-s", "/opt/ticket/quant.session", "-c", "false"],
        ),
        ({"ticket_file": {"param": "", "file": "/t"}}, ["-s", "/t", "-c", "false"]),
        (
            {"certificates": {"root_cert": {"file": "/srv/ca.pem"}}},
            ["-c", "/srv/ca.pem"],
        ),
        ({"certificates": {"root_cert": {"file": False}}}, ["-c", "false"]),
        # quant keeps the last -c, so the one of a user's own parameters counts.
        (
            {"protocol": {"additional_parameters": "-c /srv/ca.pem -r 10 -t 3600"}},
            ["-c", "false", "-c", "/srv/ca.pem"],
        ),
        # As the version file held it while nothing read it: the system's list.
        ({"certificates": {"root_cert": {"param": "", "file": ""}}}, []),
    ],
    ids=[
        "h3",
        "hq-interop",
        "ticket",
        "ticket-with-a-blank-option",
        "root-certificate",
        "root-certificate-false",
        "root-certificate-in-the-parameters",
        "root-certificate-empty",
    ],
)
def test_a_quant_client_entry_of_the_version_file_reaches_the_command(
    tmp_path, warnings_of, settings, expected
):
    client = _quant_with_version(tmp_path, "client", settings)
    warnings = warnings_of(client)

    args = shlex.split(client.generate_run_command()["command_args"])

    # They stand before the additional parameters, which a later copy of the
    # same option in them therefore overrides.
    assert args == [
        *["-i", "eth0", "-e", "0x00000001"],
        *expected,
        *["-r", "10", "-t", "3600", "https://quant_server:4443/index.html"],
    ]
    quant_options(shlex.join(args), QUANT_CLIENT_OPTIONS)
    assert warnings == []


@pytest.mark.parametrize(
    ("destination", "url"),
    [
        ("192.0.2.7", "https://192.0.2.7:4443/index.html"),
        # Only 11.0.0.1 itself is ignored.
        ("11.0.0.10", "https://11.0.0.10:4443/index.html"),
        ("server.example", "https://server.example:4443/index.html"),
        ("fd00::7", "https://[fd00::7]:4443/index.html"),
        ("[fd00::7]", "https://[fd00::7]:4443/index.html"),
    ],
)
def test_a_quant_clients_destination_takes_the_place_of_its_target(
    tmp_path, warnings_of, destination, url
):
    settings = {"network": {"destination": {"value": destination}}}
    client = _quant_with_version(tmp_path, "client", settings)
    warnings = warnings_of(client)

    args = shlex.split(client.generate_run_command()["command_args"])

    assert args[-1] == url
    assert client.service_config_to_test.protocol.target == "quant_server"
    [warning] = warnings
    for text in ("quant_client", "network.destination", destination, "quant_server"):
        assert text in warning


def test_a_quant_destination_that_is_the_target_changes_and_says_nothing(
    tmp_path, warnings_of
):
    settings = {"network": {"destination": {"value": "quant_server"}}}
    client = _quant_with_version(tmp_path, "client", settings)
    warnings = warnings_of(client)

    args = shlex.split(client.generate_run_command()["command_args"])

    assert args[-1] == "https://quant_server:4443/index.html"
    assert warnings == []


@pytest.mark.parametrize(
    ("settings", "key"),
    [
        ({"protocol": {"alpn": {"value": "h3-29"}}}, "protocol.alpn.value"),
        ({"protocol": {"alpn": "h3"}}, "protocol.alpn"),
        ({"ticket_file": "/opt/ticket/t"}, "ticket_file"),
        ({"ticket_file": {"file": False}}, "ticket_file.file"),
        ({"ticket_file": {"param": "-s x", "file": "/t"}}, "ticket_file.param"),
        (
            {"certificates": {"root_cert": {"file": "/opt/$HOME/ca"}}},
            "certificates.root_cert.file",
        ),
        ({"certificates": {"root_cert": {"file": 5}}}, "certificates.root_cert.file"),
        *(
            ({"certificates": {"root_cert": {"file": file}}}, repr(file))
            for file in ("~/ca.pem", "ca.pem", "False", "falsehood", "-x")
        ),
        ({"ticket_file": {"file": "~/session"}}, "ticket_file.file '~/session'"),
        *(
            ({"network": {"destination": {"value": value}}}, "network.destination")
            for value in (
                *("192.0.2.7:4443", "a b", "a/b", "$HOST", "-h", "fe80::1%eth0"),
                *("[fd00::7", 7),
            )
        ),
        ({"network": {"destination": "192.0.2.7"}}, "network.destination"),
    ],
)
def test_an_unusable_quant_client_entry_names_the_service_and_the_key(
    tmp_path, settings, key
):
    client = _quant_with_version(tmp_path, "client", settings)

    with pytest.raises(ValueError) as refusal:
        client.generate_run_command()

    assert "quant_client" in str(refusal.value)
    assert key in str(refusal.value)


def test_a_shell_or_glob_character_in_a_quant_client_file_is_refused(tmp_path):
    # Every character PANTHER refuses in the values quant's commands carry bare.
    client = build(tmp_path, "quant", "quant")["quant_client"]
    block = copy.deepcopy(client.service_config_to_test.version.client)
    client.service_config_to_test.version.client = block

    for char in " \t\n'\"`$()&;|<>*\\?[]{}":
        file = f"/opt/a{char}b"
        block["ticket_file"]["file"] = file
        with pytest.raises(ValueError) as refusal:
            client.generate_run_command()
        assert f"client ticket_file.file {file!r} holds {char!r}" in str(refusal.value)


# The entries of quant's version file as they shipped while nothing read them.
_FORMER_QUANT = {
    "server": {
        "initial_version": "0x00000000",
        "protocol": {"alpn": {"param": "", "value": ""}},
        "network": {"destination": {"param": "", "value": "10.0.0.1"}},
        "certificates": {
            "cert": {"local_file": "config/certs/cert.pem"},
            "key": {"local_file": "config/certs/key.pem"},
            "root_cert": {"param": "", "file": ""},
        },
        "ticket_file": {"param": "", "file": ""},
    },
    "client": {
        "protocol": {"alpn": {"param": "", "value": ""}},
        "network": {"destination": {"param": "", "value": "11.0.0.1"}},
        "certificates": {
            "cert": {"param": "", "file": ""},
            "key": {"param": "", "file": ""},
            "root_cert": {"param": "", "file": ""},
        },
        "ticket_file": {"param": "", "file": ""},
    },
}


@pytest.mark.parametrize(
    ("role", "ignored"),
    [
        ("server", ["config/certs/cert.pem", "config/certs/key.pem"]),
        ("client", ["11.0.0.1"]),
    ],
)
def test_a_copy_of_quants_former_entries_is_ignored_with_a_warning(
    tmp_path, monkeypatch, warnings_of, role, ignored
):
    # The two files are ignored by their text, though they exist here.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config" / "certs").mkdir(parents=True)
    for name in ("cert.pem", "key.pem"):
        (tmp_path / "config" / "certs" / name).write_text("mine")
    manager = _quant_with_version(tmp_path, role, _FORMER_QUANT[role])
    warnings = warnings_of(manager)
    volumes = list(manager.volumes)

    args = shlex.split(manager.generate_run_command()["command_args"])

    # The command of the version file as it was: no -c for the client.
    assert args == (
        [
            *["-i", "eth0", "-p", "4443", "-c", "/opt/certs/cert.pem"],
            *["-k", "/opt/certs/key.pem", "-d", "/var/www"],
            *["-q", "/app/logs/artifacts", "-v", "5"],
            *["-x", "1000", "-o", "-t", "3600"],
        ]
        if role == "server"
        else [
            *["-i", "eth0", "-e", "0x00000001", "-r", "10", "-t", "3600"],
            "https://quant_server:4443/index.html",
        ]
    )
    assert manager.volumes == volumes
    assert len(warnings) == len(ignored)
    for value, warning in zip(ignored, warnings):
        assert value in warning
        assert "is ignored" in warning
        assert f"quant_{role}" in warning


def test_an_entry_that_left_quants_version_file_still_loads_and_does_nothing(
    tmp_path, warnings_of
):
    settings = {
        "initial_version": "0xff00001d",
        "protocol": {"alpn": {"param": "-a", "value": "hq-29"}},
        "network": {"destination": {"param": "-D", "value": "192.0.2.7"}},
        "certificates": {"root_cert": {"param": "-C", "file": "/srv/ca.pem"}},
        "ticket_file": {"param": "-T", "file": "/srv/t"},
    }
    server = _quant_with_version(tmp_path, "server", settings)
    warnings = warnings_of(server)

    pairs, rest = quant_options(
        server.generate_run_command()["command_args"], QUANT_SERVER_OPTIONS
    )

    assert pairs == QUANT_SERVER_ARGS + [("-x", "1000"), ("-o", ""), ("-t", "3600")]
    assert rest == []
    assert warnings == []


def _own_pair(folder, **pieces):
    """Write a certificate and a key and return the server block that names them.

    A piece given by name is the ``local_file`` in the block instead.
    """
    folder.mkdir(exist_ok=True)
    local = {}
    for piece in ("cert", "key"):
        (folder / f"{piece}.pem").write_text("mine")
        local[piece] = pieces.get(piece, str(folder / f"{piece}.pem"))
    return {
        "certificates": {piece: {"local_file": local[piece]} for piece in local},
    }


def test_a_quant_servers_own_certificate_is_mounted_at_the_files_it_reads(
    tmp_path, monkeypatch, warnings_of
):
    monkeypatch.chdir(tmp_path)
    settings = _own_pair(tmp_path / "mine", key="mine/key.pem")
    server = _quant_with_version(tmp_path, "server", settings)
    warnings = warnings_of(server)
    volumes = list(server.volumes)

    commands = [server.generate_run_command() for _ in range(2)]

    # A second command adds no second mount, and the command names the same files.
    assert server.volumes == [
        *volumes,
        f"{tmp_path}/mine/cert.pem:/opt/certs/cert.pem:ro",
        f"{tmp_path}/mine/key.pem:/opt/certs/key.pem:ro",
    ]
    assert server.own_certificate_mounts == server.volumes[-2:]
    pairs, _ = quant_options(commands[1]["command_args"], QUANT_SERVER_OPTIONS)
    assert pairs[: len(QUANT_SERVER_ARGS)] == QUANT_SERVER_ARGS
    assert commands[0] == commands[1]
    assert warnings == []


@pytest.mark.parametrize(
    ("pieces", "fields", "text"),
    [
        ({"key": ""}, {}, "certificates.cert.local_file"),
        ({"cert": None}, {}, "certificates.key.local_file"),
        ({"cert": "config/certs/cert.pem"}, {}, "certificates.key.local_file"),
        ({"cert": 5}, {}, "certificates.cert.local_file 5 is not text"),
        ({"cert": "/no/such.pem"}, {}, "certificates.cert.local_file"),
        ({"cert": "/"}, {}, "is no file on this computer"),
        ({"key": "a:b.pem"}, {}, "certificates.key.local_file"),
        ({"key": "a$b.pem"}, {}, "certificates.key.local_file"),
        *(
            ({}, {"volumes": f'["/srv/other.pem:{target}"]'}, f"other.pem:{target}")
            for target in ("/opt/certs/key.pem", "/opt/certs/../certs//key.pem")
        ),
    ],
    ids=[
        "no-key",
        "no-certificate",
        "a-former-certificate",
        "a-number",
        "no-such-file",
        "a-folder",
        "a-colon",
        "a-dollar",
        "a-volume-on-the-same-file",
        "a-volume-on-another-spelling-of-the-file",
    ],
)
def test_an_unusable_certificate_of_a_quant_servers_own_is_refused(
    tmp_path, monkeypatch, pieces, fields, text
):
    monkeypatch.chdir(tmp_path)
    for name in ("a:b.pem", "a$b.pem"):
        (tmp_path / name).write_text("mine")
    settings = _own_pair(tmp_path / "mine", **pieces)
    fields = {**fields, "version": json.dumps({"server": settings})}
    server = build(tmp_path, "quant", "quant", fields)["quant_server"]

    with pytest.raises(ValueError) as refusal:
        server.generate_run_command()

    assert "quant_server" in str(refusal.value)
    assert text in str(refusal.value)


def test_a_quant_servers_own_certificate_may_lie_in_the_home_folder(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = _own_pair(tmp_path / "mine", cert="~/mine/cert.pem")
    server = _quant_with_version(tmp_path, "server", settings)

    server.generate_run_command()

    assert f"{tmp_path}/mine/cert.pem:/opt/certs/cert.pem:ro" in server.volumes


@pytest.mark.parametrize(
    ("file", "setting", "reason"),
    [
        ("cert.pem", "false", "must be an absolute path"),
        ("/srv/a:b.pem", "false", "must be an absolute path without ':'"),
        ("/srv/$A.pem", "false", "must be an absolute path without ':'"),
        ("/srv/a b.pem", "false", "holds whitespace"),
        ("/app/entrypoint.sh", "false", "which PANTHER mounts itself"),
        ("/app/../app/logs/", "false", "which PANTHER mounts itself"),
        ("/opt/certs", "true", "which PANTHER mounts itself"),
        ("/opt/certs/key.pem", "false", "of the service already mounts"),
    ],
)
def test_a_quant_servers_own_certificate_is_refused_where_it_cannot_be_mounted(
    tmp_path, file, setting, reason
):
    settings = _own_pair(tmp_path / "mine")
    settings["certificates"]["cert"]["file"] = file
    fields = {
        "version": json.dumps({"server": settings}),
        "generate_new_certificates": setting,
    }
    server = build(tmp_path, "quant", "quant", fields)["quant_server"]

    with pytest.raises(ValueError) as refusal:
        server.generate_run_command()

    for text in ("quant_server", "certificates.", file, reason):
        assert text in str(refusal.value)


def test_the_quant_request_path_is_percent_encoded(tmp_path):
    client = build(
        tmp_path, "quant", "quant", client_fields={"request_path": '"dir/a?b"'}
    )["quant_client"]

    _, urls = quant_options(
        client.generate_run_command()["command_args"], QUANT_CLIENT_OPTIONS
    )

    assert urls == ["https://quant_server:4443/dir/a%3Fb"]


@pytest.mark.parametrize(
    ("request_path", "url_path"),
    [
        # An octet already encoded is kept, not encoded again.
        ("/dir/a%20b", "/dir/a%20b"),
        ("/%7Euser/%c3%a9", "/%7Euser/%c3%a9"),
        # RFC 3986's pchar: unreserved, sub-delims, ':' and '@' (the
        # sub-delims a shell reads, $&'()*;, are refused before encoding).
        ("/a:b@c/-._~", "/a:b@c/-._~"),
        ("/!+,=", "/!+,="),
        # Outside the path set: encoded.
        ("/a?b#c", "/a%3Fb%23c"),
        ("/100%", "/100%25"),
        ("/%zz", "/%25zz"),
        ("/é", "/%C3%A9"),
    ],
)
def test_only_characters_outside_a_uri_path_are_percent_encoded(
    tmp_path, request_path, url_path
):
    client = build(
        tmp_path,
        "quant",
        "quant",
        client_fields={"request_path": json.dumps(request_path)},
    )["quant_client"]

    _, urls = quant_options(
        client.generate_run_command()["command_args"], QUANT_CLIENT_OPTIONS
    )

    assert urls == ["https://quant_server:4443" + url_path]


# --- the Dockerfiles that build the binaries -----------------------------------

QUIC_IUTS = Path(panther.__file__).parent / "plugins" / "services" / "iut" / "quic"


def instructions(dockerfile):
    """Return a Dockerfile's instructions, continuation lines joined, comments out."""
    result, current = [], ""
    for line in dockerfile.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
            continue
        result.append(current + stripped)
        current = ""
    if current:
        result.append(current)
    return result


def first_run(steps, needle):
    """Return the index of the first RUN instruction that contains ``needle``."""
    return next(
        index
        for index, step in enumerate(steps)
        if step.startswith("RUN ") and needle in step
    )


@pytest.mark.parametrize("name", ["Dockerfile", "Dockerfile.buildkit"])
def test_lsquic_installs_libevent_before_its_cmake(name):
    # Without event2/event.h, lsquic's CMake builds none of bin/'s programs, so
    # neither http_server nor http_client would exist.
    steps = instructions(QUIC_IUTS / "lsquic" / name)

    libevent = first_run(steps, "libevent-dev")
    lsquic_cmake = first_run(steps, "-DBORINGSSL_DIR")

    assert libevent < lsquic_cmake
    assert "apt-get update" in steps[libevent]
    assert "apt-get install" in steps[libevent]


def test_a_failed_quiche_buildkit_build_fails_the_image():
    steps = instructions(QUIC_IUTS / "quiche" / "Dockerfile.buildkit")

    build_step = steps[first_run(steps, "cargo build")]
    test_step = steps[first_run(steps, "cargo test")]

    assert (
        build_step == "RUN cargo build --locked --bin quiche-server --bin quiche-client"
    )
    assert test_step == "RUN cargo test || true"


QUANT_IMAGE = (
    "ntap/quant@sha256:"
    "f685d872d0937dbc17c152a48829eb9f2bd7c8fad6620d8883d3de654fbde3e3"
)


def from_steps(steps):
    """Return the indexes of a Dockerfile's FROM instructions."""
    return [index for index, step in enumerate(steps) if step.startswith("FROM ")]


QUANT_DOCKERFILES = ["Dockerfile", "Dockerfile.buildkit"]

ENTRYPOINT = (
    Path(panther.__file__).parent
    / "plugins"
    / "environments"
    / "network_environment"
    / "docker_compose"
    / "templates"
    / "entrypoint.sh.jinja"
)

# Busybox, which quant's Alpine image carries, gives these commands (applets
# of Alpine's default busybox build).
BUSYBOX = "busybox"

# The package that gives each command PANTHER's entrypoint runs in quant's
# image. A command the entrypoint gains must be added here, with its package.
ENTRYPOINT_COMMAND_PACKAGES = {
    "bash": "bash",
    # GNU timeout: the run timeout wraps the service command.
    "timeout": "coreutils",
    # nc: no entrypoint command runs it; the quant images still install it.
    "nc": "netcat-openbsd",
    "ldd": "musl-utils",
    "getent": "musl-utils",
    # ip -o addr show, ip link set ... mtu.
    "ip": "iproute2",
    **{
        name: BUSYBOX
        for name in (
            "awk basename cat chmod cp cut date dirname env expr find grep head "
            "hostname id ln ls mkdir mktemp mv nslookup od ping ps readlink rm "
            "sed seq setsid sleep sort stat tail tee touch tr uname uniq wc "
            "which xargs"
        ).split()
    },
}

# The packet capture the network environment adds to each service's pre-run
# commands runs tshark; nothing in PANTHER runs jq.
PACKET_CAPTURE_PACKAGES = {"tshark": "tshark"}

# Words that are the shell's, not commands a package gives.
SHELL_WORDS = (
    set(SHELL_BUILTINS)
    | set(SHELL_CONTROL_STRUCTURES)
    | {":", "true", "false", "break", "continue", "[", "[[", "]]", "!", "{", "}"}
    | {"in"}
)

_JINJA_VALUE = "@jinja@"
_OPERATORS = (
    "&&",
    "||",
    ";;",
    "|&",
    ">>",
    "<<",
    "&>",
    ">&",
    ";",
    "|",
    "&",
    "(",
    ")",
    ">",
    "<",
)
_REDIRECTIONS = {">>", "<<", "&>", ">&", ">", "<"}
_COMMAND_STARTS = {"&&", "||", "|&", ";", "|", "&", "("}
_HEREDOC = re.compile(
    r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n(.*?)^[ \t]*\2[ \t]*$", re.S | re.M
)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(\[[^]]*\])?\+?=")

# Commands that run the command named after them: for each, its options that
# take a value (the next word) and how many words it takes before the command
# (timeout's duration). env's NAME=VALUE words read as assignments.
_PREFIX_COMMANDS = {
    "setsid": (frozenset(), 0),
    "timeout": (frozenset({"-s", "--signal", "-k", "--kill-after"}), 1),
    "exec": (frozenset({"-a"}), 0),
    "env": (frozenset({"-u", "--unset", "-C", "--chdir"}), 0),
    "xargs": (frozenset({"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s"}), 0),
    "command": (frozenset(), 0),
}


def template_shell_text(template):
    """Return a Jinja template's text with its tags dropped, read by Jinja's lexer.

    Each ``{{ ... }}`` becomes the word ``@jinja@``; statements and comments go,
    so the commands of every branch remain.
    """
    parts = []
    for _, token, value in jinja2.Environment().lex(template):
        if token == "data":
            parts.append(value)
        elif token == "variable_begin":
            parts.append(_JINJA_VALUE)
    text = "".join(parts)
    # A here-document's body is data, not commands.
    return _HEREDOC.sub(lambda m: m.group(0)[: m.start(3) - m.start(0)], text)


def _balanced_end(text, i, opening, closing):
    """Return the index after the ``closing`` that matches an ``opening`` before i."""
    depth = 1
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "'":
            i = text.index("'", i + 1) + 1
            continue
        if char == '"':
            i, _ = _double_quoted_end(text, i + 1)
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError(f"no {closing!r} closes the text at {i}")


def _expansion_end(text, i, substitutions):
    """Return the index after the ``$(...)`` or ``${...}`` at i.

    A command substitution's text is added to ``substitutions``.
    """
    if text.startswith("$((", i):
        return _balanced_end(text, i + 2, "(", ")")
    if text.startswith("$(", i):
        end = _balanced_end(text, i + 2, "(", ")")
        substitutions.append(text[i + 2 : end - 1])
        return end
    return _balanced_end(text, i + 2, "{", "}")


def _double_quoted_end(text, i):
    """Return the index after the double-quoted text at i, and its substitutions."""
    substitutions = []
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
        elif char == '"':
            return i + 1, substitutions
        elif text.startswith("$(", i) or text.startswith("${", i):
            i = _expansion_end(text, i, substitutions)
        else:
            i += 1
    raise ValueError("unclosed double quote")


def _word_end(text, i):
    """Return the index after the shell word at i, and its command substitutions."""
    substitutions = []
    while i < len(text):
        char = text[i]
        if char in " \t\n;|&()<>":
            break
        if char == "\\":
            i += 2
        elif char == "'":
            i = text.index("'", i + 1) + 1
        elif char == '"':
            i, found = _double_quoted_end(text, i + 1)
            substitutions += found
        elif text.startswith("$(", i) or text.startswith("${", i):
            i = _expansion_end(text, i, substitutions)
        else:
            i += 1
    return i, substitutions


def _shell_tokens(text):
    """Split shell text into ("newline"|"op"|"word", value, details) tokens.

    A word's details are its command substitutions and, when the word is one
    double-quoted string, that string's text.
    """
    tokens, i = [], 0
    while i < len(text):
        char = text[i]
        if char == "\n":
            tokens.append(("newline", char, None))
            i += 1
        elif char in " \t":
            i += 1
        elif text.startswith("\\\n", i):
            i += 2
        elif char == "#":
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif any(text.startswith(op, i) for op in _OPERATORS):
            op = next(op for op in _OPERATORS if text.startswith(op, i))
            tokens.append(("op", op, None))
            i += len(op)
        else:
            end, substitutions = _word_end(text, i)
            word = text[i:end]
            i = end
            if word.isdigit() and i < len(text) and text[i] in "<>":
                continue  # the file descriptor of a redirection
            quoted = None
            if word.startswith('"') and _double_quoted_end(word, 1)[0] == len(word):
                quoted = word[1:-1]
            tokens.append(("word", word, (substitutions, quoted)))
    return tokens


def _quoted_argument(tokens, index):
    """Return the text of the double-quoted word at ``index``, or None."""
    if index < len(tokens) and tokens[index][0] == "word":
        return tokens[index][2][1]
    return None


def shell_commands(text, found=None, defined=None):
    """Return the command names a shell text runs and the functions it defines.

    A command is a word in command position: at a line's start, after a
    control operator or ``(``, after ``if``, ``then``, ``do``, ``else``,
    ``elif``, ``while``, ``until``, ``!`` or ``{``, after an assignment, and
    after ``setsid``, ``timeout``, ``exec``, ``env``, ``xargs`` or
    ``command`` with their options (and timeout's duration, and env's
    assignments). Command substitutions are read the same way, and so is
    the command text in a double-quoted string that a ``*CMD`` variable is
    assigned, that ``bash -c`` or ``eval`` runs, or that is the second argument
    of the entrypoint's execute_with_error_tracking, which runs it with
    ``bash -c``. Words in ``[[ ... ]]``, case patterns, redirection targets and
    words that start with ``$`` (or ``"$``) or hold a Jinja value are not
    commands.
    """
    found = set() if found is None else found
    defined = set() if defined is None else defined
    tokens = _shell_tokens(text)
    at_command, case_state, prefix, i = True, None, None, 0
    while i < len(tokens):
        kind, value, details = tokens[i]
        if kind == "newline":
            at_command = case_state != "pattern"
            prefix = None
            i += 1
            continue
        if kind == "op":
            if value in _REDIRECTIONS:
                if i + 1 < len(tokens) and tokens[i + 1][0] == "word":
                    for substitution in tokens[i + 1][2][0]:
                        shell_commands(substitution, found, defined)
                    i += 1
                i += 1
                continue
            prefix = None
            if value == ";;":
                case_state, at_command = "pattern", False
            elif value == ")" and case_state == "pattern":
                case_state, at_command = "body", True
            elif value in _COMMAND_STARTS:
                at_command = True
            i += 1
            continue
        substitutions, _ = details
        for substitution in substitutions:
            shell_commands(substitution, found, defined)
        if case_state == "pattern":
            if value == "esac":
                case_state = None
            i += 1
            continue
        if case_state == "subject" and value == "in":
            case_state, at_command = "pattern", False
            i += 1
            continue
        if prefix is not None:
            # The options and leading words of a command that runs another.
            takes_value, words_left = prefix
            if value.startswith("-") and value != "-":
                i += 2 if value in takes_value else 1
                continue
            if words_left:
                prefix = (takes_value, words_left - 1)
                i += 1
                continue
            prefix = None
        if not at_command:
            i += 1
            continue
        if value == "[[":
            while i < len(tokens) and tokens[i][1] != "]]":
                if tokens[i][0] == "word":
                    for substitution in tokens[i][2][0]:
                        shell_commands(substitution, found, defined)
                i += 1
            at_command = False
        elif value == "case":
            case_state, at_command = "subject", False
        elif value in {"if", "then", "do", "else", "elif", "while", "until", "!", "{"}:
            pass
        elif value in {"fi", "done", "esac", "}"}:
            at_command = False
        elif _ASSIGNMENT.match(value):
            name, _, rest = value.partition("=")
            quoted = rest[1:-1] if rest.startswith('"') else None
            if name.endswith("CMD") and quoted is not None:
                shell_commands(quoted, found, defined)
        elif tokens[i + 1 : i + 3] == [("op", "(", None), ("op", ")", None)]:
            defined.add(value)
            i += 2
        elif value.lstrip('"').startswith("$") or _JINJA_VALUE in value:
            at_command = False
        else:
            found.add(value)
            prefix = _PREFIX_COMMANDS.get(value)
            at_command = prefix is not None
            if value == "bash" and i + 1 < len(tokens) and tokens[i + 1][1] == "-c":
                quoted = _quoted_argument(tokens, i + 2)
            elif value == "eval":
                quoted = _quoted_argument(tokens, i + 1)
            elif value == "execute_with_error_tracking":
                quoted = _quoted_argument(tokens, i + 2)
            else:
                quoted = None
            if quoted is not None:
                shell_commands(quoted, found, defined)
        i += 1
    return found, defined


def entrypoint_commands():
    """Return the commands the entrypoint template runs, less functions and builtins."""
    found, defined = shell_commands(template_shell_text(ENTRYPOINT.read_text()))
    return found - defined - SHELL_WORDS


def test_the_entrypoint_command_reader_finds_the_entrypoints_tools():
    commands = entrypoint_commands()

    # The binary check, the hostname lookup, the run timeout (a command
    # string), the MTU step (a template branch) and the service command's shell.
    assert {"ldd", "getent", "timeout", "ip", "bash", "setsid"} <= commands
    assert not commands & {"log", "resolve_hostname", "execute_with_error_tracking"}
    assert not commands & {"decimal", "hex", "server", "ENDOFCOMMAND"}


def test_every_command_the_entrypoint_runs_has_a_known_package():
    unmapped = entrypoint_commands() - set(ENTRYPOINT_COMMAND_PACKAGES)

    assert unmapped == set()


@pytest.mark.parametrize(
    "line",
    [
        "setsid curl http://x",
        "timeout 5 curl -s http://x",
        "timeout -s KILL 5 curl http://x",
        "exec curl http://x",
        "exec -a name curl http://x",
        "env A=1 curl http://x",
        "env -u B A=1 curl http://x",
        "echo x | xargs curl",
        "echo x | xargs -I {} curl {}",
        "command curl http://x",
        "command -v curl",
    ],
)
def test_the_entrypoint_command_reader_finds_a_command_another_runs(line):
    found, _ = shell_commands(line)

    assert "curl" in found


def test_the_entrypoint_command_reader_takes_no_expansion_for_a_command():
    found, _ = shell_commands('command -v "$WRAPPER"\ntimeout 5 $CMD\n')

    assert found == {"command", "timeout"}


def final_stage(name):
    """Return a quant build file's instructions and those of its final stage."""
    steps = instructions(QUIC_IUTS / "quant" / name)
    return steps, steps[from_steps(steps)[-1] :]


def run_commands(stage):
    """Return the shell commands of a stage's RUN steps, each as its words."""
    return [
        shlex.split(command)
        for step in stage
        if step.startswith("RUN ")
        for command in step[len("RUN ") :].split("&&")
    ]


@pytest.mark.parametrize("name", QUANT_DOCKERFILES)
def test_the_quant_build_file_text_ends_on_the_pinned_image(name):
    # quant's binaries are linked against musl and the image's own shared
    # libraries, so the image Docker keeps is quant's pinned image itself.
    steps, stage = final_stage(name)

    image = [word for word in stage[0].split()[1:] if not word.startswith("--")][0]
    assert image == QUANT_IMAGE
    assert [steps[index] for index in from_steps(steps)] == [stage[0]]
    assert not [
        step
        for step in steps
        if "BASE_IMAGE}" in step or "apt-get" in step or "ntap/quant:latest" in step
    ]


@pytest.mark.parametrize("name", QUANT_DOCKERFILES)
def test_the_quant_build_file_text_installs_a_package_for_each_entrypoint_command(
    name,
):
    _, stage = final_stage(name)
    installs = [
        command[3:]
        for command in run_commands(stage)
        if command[:3] == ["apk", "add", "--no-cache"]
    ]
    needed = {
        ENTRYPOINT_COMMAND_PACKAGES[command]: command
        for command in entrypoint_commands()
        if command in ENTRYPOINT_COMMAND_PACKAGES
    }
    needed.update({package: tool for tool, package in PACKET_CAPTURE_PACKAGES.items()})
    needed.pop(BUSYBOX, None)

    assert len(installs) == 1
    missing = {
        package: command
        for package, command in needed.items()
        if package not in installs[0]
    }
    assert missing == {}


@pytest.mark.parametrize("name", QUANT_DOCKERFILES)
def test_the_quant_build_file_text_runs_every_step_before_its_user_switch(name):
    # A non-root USER_N cannot create directories under /.
    _, stage = final_stage(name)

    users = [index for index, step in enumerate(stage) if step.startswith("USER ")]
    runs = [index for index, step in enumerate(stage) if step.startswith("RUN ")]

    assert len(users) == 1
    assert runs
    assert max(runs) < users[0]


@pytest.mark.parametrize("name", QUANT_DOCKERFILES)
def test_the_quant_build_file_text_links_the_binaries_and_makes_the_root(
    tmp_path, name
):
    managers = build(tmp_path, "quant", "quant")
    server = managers["quant_server"].generate_run_command()
    client = managers["quant_client"].generate_run_command()
    _, stage = final_stage(name)
    commands = run_commands(stage)

    links = {
        command[-1]: command[-2] for command in commands if command[:2] == ["ln", "-sf"]
    }
    assert links.get(server["command_binary"]) == "/bin/server"
    assert links.get(client["command_binary"]) == "/bin/client"
    [root] = [
        value
        for option, value in quant_options(
            server["command_args"], QUANT_SERVER_OPTIONS
        )[0]
        if option == "-d"
    ]
    made = [
        path
        for command in commands
        if command[:2] == ["mkdir", "-p"]
        for path in command[2:]
    ]
    for path in ("/opt/quant/bin", root, "/app/logs", "/opt/certs", "/opt/ticket"):
        assert path in made


@pytest.mark.parametrize("name", QUANT_DOCKERFILES)
def test_the_quant_build_file_text_writes_the_object_the_client_requests(
    tmp_path, name
):
    # The Ivy QUIC tester requests GET /index.html, the path quant's client
    # requests by default; without the file quant's server answers 404.
    managers = build(tmp_path, "quant", "quant")
    server = managers["quant_server"].generate_run_command()
    client = managers["quant_client"].generate_run_command()
    [root] = [
        value
        for option, value in quant_options(
            server["command_args"], QUANT_SERVER_OPTIONS
        )[0]
        if option == "-d"
    ]
    [url] = quant_options(client["command_args"], QUANT_CLIENT_OPTIONS)[1]
    _, stage = final_stage(name)
    commands = run_commands(stage)
    target = root + urlparse(url).path

    [write] = [
        index
        for index, command in enumerate(commands)
        if len(command) >= 3 and command[-2:] == [">", target]
    ]
    made_before = [
        path
        for command in commands[:write]
        if command[:2] == ["mkdir", "-p"]
        for path in command[2:]
    ]

    assert urlparse(url).path == "/index.html"
    # The file is written into a directory the image has already made.
    assert posixpath.dirname(target) in made_before


# --- mvfst ---------------------------------------------------------------------

MVFST = QUIC_IUTS / "mvfst"
MVFST_DOCKERFILES = ["Dockerfile", "Dockerfile.buildkit"]
MVFST_REPOSITORY = "https://github.com/facebookincubator/mvfst.git"
MVFST_SAMPLES = "/opt/mvfst/_build/build/quic/samples"

# Where each file under file_to_change/rfc9000/ goes in mvfst's source tree.
MVFST_OVERLAYS = {
    "echo/EchoClient.h": "quic/samples/echo/EchoClient.h",
    "echo/EchoHandler.h": "quic/samples/echo/EchoHandler.h",
    "echo/EchoServer.h": "quic/samples/echo/EchoServer.h",
    "echo/LogQuicStats.h": "quic/samples/echo/LogQuicStats.h",
    "echo/main.cpp": "quic/samples/echo/main.cpp",
    "QuicClientTransport.h": "quic/client/QuicClientTransport.h",
    "QuicConstants.h": "quic/QuicConstants.h",
}


def echo_flags():
    """Return the flag names the echo binary accepts.

    The gflags the shipped echo sample defines, plus glog's ``v`` and
    ``stop_logging_if_full_disk``. gflags rejects any other name and the
    program exits.
    """
    source = (MVFST / "file_to_change" / "rfc9000" / "echo" / "main.cpp").read_text()
    defined = set(re.findall(r"\bDEFINE_\w+\(\s*(\w+)", source))
    return defined | {"v", "stop_logging_if_full_disk"}


def gflags(args):
    """Split echo arguments into (name, value) pairs; a bare flag's value is None."""
    pairs = []
    for token in shlex.split(args):
        assert token.startswith("-") and not token.startswith("--"), token
        name, _, value = token[1:].partition("=")
        pairs.append((name, value if "=" in token else None))
    return pairs


MVFST_SERVER_FLAGS = [
    ("host", "0.0.0.0"),
    ("port", "4443"),
    ("mode", "server"),
]
MVFST_CLIENT_FLAGS = [
    ("host", "mvfst_server"),
    ("port", "4443"),
    ("mode", "client"),
]


def test_the_mvfst_server_runs_the_echo_sample_on_every_address(tmp_path):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]

    command = server.generate_run_command()

    assert command["command_binary"] == MVFST_SAMPLES + "/echo"
    assert command["working_dir"] == MVFST_SAMPLES
    assert command["environment"] == {}
    pairs = gflags(command["command_args"])
    assert pairs == MVFST_SERVER_FLAGS + [("v", "10")]
    assert {name for name, _ in pairs} <= echo_flags()
    assert server.initialize_commands()["run_cmd"] == command


def test_the_mvfst_client_connects_to_the_server(tmp_path):
    client = build(tmp_path, "mvfst", "mvfst")["mvfst_client"]

    command = client.generate_run_command()

    assert command["command_binary"] == MVFST_SAMPLES + "/echo"
    assert command["working_dir"] == MVFST_SAMPLES
    pairs = gflags(command["command_args"])
    assert pairs == MVFST_CLIENT_FLAGS + [
        ("v", "10"),
        ("stop_logging_if_full_disk", None),
    ]
    assert {name for name, _ in pairs} <= echo_flags()
    assert client.initialize_commands()["run_cmd"] == command


def test_a_mvfst_peer_runs_the_echo_client(tmp_path):
    # Without -mode=client the echo sample runs a server.
    client = build(tmp_path, "mvfst", "mvfst")["mvfst_client"]
    client.service_config_to_test.protocol.role = ProtocolRole.PEER

    pairs = gflags(client.generate_run_command()["command_args"])

    assert ("mode", "client") in pairs


MVFST_SERVER_PARAMETERS = [("v", "10")]
MVFST_CLIENT_PARAMETERS = [("v", "10"), ("stop_logging_if_full_disk", None)]


def test_without_a_version_mvfst_uses_the_rfc9000_defaults(tmp_path):
    # Without protocol.version the version config is rfc9000's; without that
    # one, the plugin's own defaults render the same command.
    managers = build(tmp_path, "mvfst", "mvfst", version=None)
    rfc9000 = yaml.safe_load((MVFST / "version_configs" / "rfc9000.yaml").read_text())
    for name, expected in (
        ("mvfst_server", MVFST_SERVER_FLAGS + MVFST_SERVER_PARAMETERS),
        ("mvfst_client", MVFST_CLIENT_FLAGS + MVFST_CLIENT_PARAMETERS),
    ):
        manager = managers[name]
        implementation = manager.service_config_to_test.implementation
        assert implementation.version_config == rfc9000
        implementation.version_config = {}

        command = manager.generate_run_command()

        assert command["command_binary"] == MVFST_SAMPLES + "/echo", name
        assert gflags(command["command_args"]) == expected, name
        assert manager.initialize_commands()["run_cmd"] == command
        # The same command as the rfc9000 version config's.
        implementation.version_config = rfc9000
        assert manager.generate_run_command() == command, name


@pytest.mark.parametrize("version", ["draft29", "draft27-vuln1", "draft27-vuln2"])
def test_each_mvfst_version_config_runs_the_echo_sample(tmp_path, warnings_of, version):
    # These configs pin commits that do not exist upstream, so no image can be
    # built from them; their blocks still render the echo sample's command.
    managers = build(tmp_path, "mvfst", "mvfst", version=version)
    for name, expected in (
        ("mvfst_server", MVFST_SERVER_FLAGS + MVFST_SERVER_PARAMETERS),
        ("mvfst_client", MVFST_CLIENT_FLAGS + MVFST_CLIENT_PARAMETERS),
    ):
        manager = managers[name]
        implementation = manager.service_config_to_test.implementation
        assert implementation.version_config["version"] == version
        assert "dependencies" not in implementation.version_config
        warnings = warnings_of(manager)

        command = manager.generate_run_command()

        assert command["command_binary"] == MVFST_SAMPLES + "/echo", name
        pairs = gflags(command["command_args"])
        assert pairs == expected, name
        assert {flag for flag, _ in pairs} <= echo_flags()
        assert warnings == []


def test_a_mvfst_version_config_block_is_used_as_it_stands(tmp_path):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(
        server,
        lambda block: block.update(
            {
                "protocol": {"additional_parameters": "-v=2"},
                "binary": {"dir": "/srv/mvfst", "name": "bin/echo"},
                "network": {"host": "::", "port": 5443},
            }
        ),
    )

    command = server.generate_run_command()

    assert command["command_binary"] == "/srv/mvfst/bin/echo"
    assert command["working_dir"] == "/srv/mvfst"
    assert gflags(command["command_args"]) == [
        ("host", "::"),
        ("port", "5443"),
        ("mode", "server"),
        ("v", "2"),
    ]


def _with_server_block(server, change):
    implementation = server.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    change(version_config["server"])
    implementation.version_config = version_config


@pytest.mark.parametrize(
    ("change", "keys"),
    [
        (lambda block: _set(block, "network", {}), ["network.host", "network.port"]),
        (lambda block: _drop(block, "network.host"), ["network.host"]),
        (lambda block: _set(block, "network.port", ""), ["network.port"]),
        (lambda block: _set(block, "network.port", 0), ["network.port"]),
        (lambda block: _set(block, "network.port", -1), ["network.port"]),
        (lambda block: _set(block, "network.port", 65536), ["network.port"]),
        (lambda block: _set(block, "network.port", "quic"), ["network.port"]),
        (lambda block: _set(block, "network.port", True), ["network.port"]),
        # int() refuses a digit string longer than Python's digit limit.
        (lambda block: _set(block, "network.port", "1" * 5000), ["network.port"]),
        # A port has at most five characters: only a zero-padded one longer
        # than five characters falls back ('04443' stays usable).
        (lambda block: _set(block, "network.port", "004443"), ["network.port"]),
        (lambda block: _drop(block, "binary"), ["binary.dir", "binary.name"]),
        (lambda block: _set(block, "binary.name", ""), ["binary.name"]),
        # The binary's directory and name are joined as paths and rendered
        # unquoted: only non-empty text holding no whitespace is usable.
        (lambda block: _set(block, "binary.name", 0), ["binary.name"]),
        (lambda block: _set(block, "binary.name", False), ["binary.name"]),
        (lambda block: _set(block, "binary.name", []), ["binary.name"]),
        (lambda block: _set(block, "binary.name", {}), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "  "), ["binary.name"]),
        (lambda block: _set(block, "binary.dir", 0), ["binary.dir"]),
        (lambda block: _set(block, "binary.name", " ./echo "), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "./my echo"), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "./echo\n"), ["binary.name"]),
        # U+00A0 is no word boundary for shlex, but it is whitespace and
        # unusable all the same.
        (lambda block: _set(block, "binary.name", "./echo\xa0"), ["binary.name"]),
    ],
    ids=[
        "network-empty",
        "no-host",
        "empty-port",
        "zero-port",
        "negative-port",
        "port-above-65535",
        "word-port",
        "boolean-port",
        "over-long-port",
        "zero-padded-port",
        "no-binary",
        "empty-binary-name",
        "zero-binary-name",
        "false-binary-name",
        "list-binary-name",
        "mapping-binary-name",
        "blank-binary-name",
        "zero-binary-dir",
        "space-padded-binary-name",
        "spaced-binary-name",
        "newline-ended-binary-name",
        "no-break-space-ended-binary-name",
    ],
)
def test_a_partial_mvfst_server_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, keys
):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(server, change)
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert command["command_binary"] == MVFST_SAMPLES + "/echo"
    assert gflags(command["command_args"]) == MVFST_SERVER_FLAGS + [("v", "10")]
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert "mvfst_server" in message


@pytest.mark.parametrize(
    ("piece", "value", "keys"),
    [
        ("binary", "./echo", ["binary.dir", "binary.name"]),
        ("binary", ["/srv", "./echo"], ["binary.dir", "binary.name"]),
        ("network", "x", ["network.host", "network.port"]),
    ],
    ids=["text-binary", "list-binary", "text-network"],
)
def test_a_mvfst_piece_that_is_not_a_mapping_is_named_in_each_warning(
    tmp_path, warnings_of, piece, value, keys
):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(server, lambda block: _set(block, piece, value))
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert command["command_binary"] == MVFST_SAMPLES + "/echo"
    assert gflags(command["command_args"]) == MVFST_SERVER_FLAGS + [("v", "10")]
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} ({piece} {value!r} is not a mapping)" in message


@pytest.mark.parametrize(
    ("piece", "keys"),
    [
        ("binary", ["binary.dir", "binary.name"]),
        ("network", ["network.host", "network.port"]),
    ],
    ids=["no-binary", "no-network"],
)
def test_a_mvfst_block_without_a_piece_names_none_in_each_warning(
    tmp_path, warnings_of, piece, keys
):
    # A missing piece is not a piece that is not a mapping: each warning shows
    # the None found for its key.
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(server, lambda block: _drop(block, piece))
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert gflags(command["command_args"]) == MVFST_SERVER_FLAGS + [("v", "10")]
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} (None);" in message


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_mvfst_command_override_does_not_spare_a_non_text_additional_parameters(
    tmp_path, role
):
    """Pin the refusal under an override: initialize_commands still raises.

    initialize_commands renders the run command before it puts the service's
    command_override in its place, so a non-text additional_parameters is
    refused even though the override would replace the whole command.
    """
    manager = build(
        tmp_path,
        "mvfst",
        "mvfst",
        **{f"{role}_fields": {"command_override": '"/bin/echo hi"'}},
    )[f"mvfst_{role}"]
    assert manager.service_config_to_test.command_override == "/bin/echo hi"
    implementation = manager.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    _set(version_config[role], "protocol.additional_parameters", 0)
    implementation.version_config = version_config

    with pytest.raises(ValueError) as raised:
        manager.initialize_commands()

    assert str(raised.value) == (
        f"mvfst_{role}: the version config's {role} additional_parameters 0 "
        "cannot be split into shell words (not text)"
    )


def test_a_mvfst_binary_block_without_a_name_keeps_its_directory(tmp_path, warnings_of):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(server, lambda block: _set(block, "binary", {"dir": "/srv"}))
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert command["command_binary"] == "/srv/echo"
    assert command["working_dir"] == "/srv"
    assert len(warnings) == 1
    assert "no usable binary.name " in warnings[0]


@pytest.mark.parametrize(
    ("port", "rendered"),
    [
        ("5443", "5443"),
        # A zero-padded port of five characters is usable. It is also the
        # default port, so only the missing warning shows it was not a fallback.
        ("04443", "4443"),
    ],
    ids=["digits", "zero-padded-five-characters"],
)
def test_a_mvfst_port_given_as_digits_renders_as_its_number(
    tmp_path, warnings_of, port, rendered
):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(server, lambda block: _set(block, "network.port", port))
    warnings = warnings_of(server)

    pairs = gflags(server.generate_run_command()["command_args"])

    assert ("port", rendered) in pairs
    assert warnings == []


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_rfc9000_mvfst_blocks_render_without_a_warning(tmp_path, warnings_of, role):
    manager = build(tmp_path, "mvfst", "mvfst")[f"mvfst_{role}"]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    # The echo command, not the mixin's placeholder (which logs no warning).
    assert command["command_binary"] == MVFST_SAMPLES + "/echo"
    assert warnings == []


@pytest.mark.parametrize("value", ["-v='10", 10, 0, False, [], {}])
def test_an_unusable_mvfst_additional_parameters_names_the_service_and_the_value(
    tmp_path, value
):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(
        server, lambda block: _set(block, "protocol.additional_parameters", value)
    )

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "mvfst_server" in message
    assert "additional_parameters" in message
    assert repr(value) in message


@pytest.mark.parametrize("value", ["-v=10", ["-v=10"], 0])
def test_a_mvfst_protocol_that_is_not_a_mapping_names_the_service_and_the_value(
    tmp_path, value
):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(server, lambda block: _set(block, "protocol", value))

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "mvfst_server" in message
    assert f"server protocol {value!r} is not a mapping" in message


def test_a_mvfst_server_address_with_a_space_stays_one_flag(tmp_path):
    server = build(tmp_path, "mvfst", "mvfst")["mvfst_server"]
    _with_server_block(server, lambda block: _set(block, "network.host", "a b"))

    pairs = gflags(server.generate_run_command()["command_args"])

    assert pairs[0] == ("host", "a b")


def mvfst_build_stage(name):
    """Return the instructions of the mvfst build file's stage that clones mvfst."""
    steps = instructions(MVFST / name)
    starts = from_steps(steps) + [len(steps)]
    clone = first_run(steps, "git clone")
    return next(
        steps[start:end]
        for start, end in zip(starts, starts[1:])
        if start < clone < end
    )


@pytest.mark.parametrize("name", MVFST_DOCKERFILES)
def test_the_mvfst_build_file_text_clones_its_source_repository(name):
    stage = mvfst_build_stage(name)

    clones = [step for step in stage if step.startswith("RUN ") and "git clone" in step]
    declared = [step for step in stage if step.startswith("ARG SOURCE_REPOSITORY")]

    # "--" ends git's options, so a value starting with "-" is the URL.
    assert clones == ['RUN git clone -- "${SOURCE_REPOSITORY}" mvfst']
    assert declared == [f"ARG SOURCE_REPOSITORY={MVFST_REPOSITORY}"]
    assert stage.index(declared[0]) < stage.index(clones[0])


@pytest.mark.parametrize("name", MVFST_DOCKERFILES)
def test_a_failed_mvfst_checkout_fails_the_build(name):
    # A fork that lacks the pinned commit fails here, as the default does.
    stage = mvfst_build_stage(name)

    checkout = " ".join(stage[first_run(stage, "git checkout")].split())

    assert checkout == (
        "RUN git checkout ${VERSION} && git submodule update --init --recursive"
    )


def test_the_plain_mvfst_build_file_runs_every_step_before_its_user_switch():
    # A non-root USER_N cannot install packages or write under / and /opt.
    steps = instructions(MVFST / "Dockerfile")

    users = [index for index, step in enumerate(steps) if step.startswith("USER ")]
    runs = [index for index, step in enumerate(steps) if step.startswith("RUN ")]

    assert len(users) == 1
    assert max(runs) < users[0]


@pytest.mark.parametrize("name", MVFST_DOCKERFILES)
def test_the_mvfst_build_file_text_lays_every_patched_file_over_the_clone(name):
    # Every file PANTHER keeps for mvfst is copied over mvfst's own before
    # build_helper.sh compiles anything.
    stage = mvfst_build_stage(name)
    kept = MVFST / "file_to_change" / "rfc9000"
    shipped = {
        path.relative_to(kept).as_posix()
        for path in (MVFST / "file_to_change").rglob("*")
        if path.is_file()
    }
    copies = [step for step in stage if step.startswith("COPY ")]
    build_step = stage.index(next(step for step in stage if "build_helper.sh" in step))

    targets = {}
    for copy_step in copies:
        source, target = copy_step.split()[1:]
        source = source.removeprefix("file_to_change/rfc9000/")
        if source.endswith("/"):
            for file in shipped:
                if file.startswith(source):
                    targets[file] = target + file.removeprefix(source)
        else:
            targets[source] = target

    assert shipped == set(MVFST_OVERLAYS)
    assert targets == {
        file: "/opt/mvfst/" + place for file, place in MVFST_OVERLAYS.items()
    }
    assert all(stage.index(copy_step) < build_step for copy_step in copies)


@pytest.mark.parametrize("name", MVFST_DOCKERFILES)
def test_the_mvfst_build_file_text_masks_no_failed_build_step(name):
    stage = mvfst_build_stage(name)
    # The steps from the clone on: mvfst's checkout, overlay and build.
    runs = [
        step
        for step in stage[first_run(stage, "git clone") :]
        if step.startswith("RUN ")
    ]

    assert "RUN bash -eu build_helper.sh -s" in runs
    assert "RUN cd _build/build/quic/samples && make" in runs
    assert not [step for step in runs if "|| true" in step or ";" in step]
    fetch = first_run(stage, "cmake-3.12.4-Linux-x86_64.sh")
    assert stage[fetch].startswith("RUN curl -fL -o cmake-3.12.4-Linux-x86_64.sh ")
    assert not [step for step in stage if "wget" in step]


@pytest.mark.parametrize("name", MVFST_DOCKERFILES)
def test_the_mvfst_build_file_text_builds_the_binary_the_commands_run(tmp_path, name):
    managers = build(tmp_path, "mvfst", "mvfst")
    stage = mvfst_build_stage(name)

    make = stage.index("RUN cd _build/build/quic/samples && make")
    workdir = [step.split()[1] for step in stage[:make] if step.startswith("WORKDIR ")][
        -1
    ]

    for manager in managers.values():
        command = manager.generate_run_command()
        assert command["command_binary"] == workdir + "/_build/build/quic/samples/echo"


@pytest.mark.parametrize("name", MVFST_DOCKERFILES)
def test_the_mvfst_build_file_text_carries_no_picotls_step(name):
    # mvfst's build fetches its own dependencies; the picotls steps were
    # picoquic's.
    text = (MVFST / name).read_text()

    assert "picotls" not in text.lower()
    assert "jq -c" not in text
    assert "perl -MCPAN" not in text


# --- aioquic -------------------------------------------------------------------

AIOQUIC = QUIC_IUTS / "aioquic"
AIOQUIC_DOCKERFILES = ["Dockerfile", "Dockerfile.buildkit"]
AIOQUIC_EXAMPLES = "/opt/aioquic/examples"
# The link the aioquic image makes to its Python's own executable: the python3
# on the image's PATH is a pyenv shim, a bash script, which the entrypoint's
# ldd check refuses.
AIOQUIC_INTERPRETER = "/usr/local/bin/aioquic-python"
AIOQUIC_ENVIRONMENT = {"PYTHONPATH": "/opt/aioquic", "PYTHONUNBUFFERED": "1"}
# The options each command passes, as its example program parses them (the
# options left at their default are left out).
AIOQUIC_SERVER_OPTIONS = {
    "host": "0.0.0.0",
    "port": "4443",
    "certificate": "/opt/certs/cert.pem",
    "private_key": "/opt/certs/key.pem",
    "legacy_http": True,
}
AIOQUIC_CLIENT_OPTIONS = {
    "url": ["https://aioquic_server:4443/"],
    "output_dir": "/app/logs/artifacts",
    "insecure": True,
    "legacy_http": True,
}

# The options of aioquic's examples/http3_server.py and examples/http3_client.py
# at its release tag 1.9.3, as (flags, takes a value). argparse makes either
# program exit with status 2 on any other option, or on an option missing its
# value; the server requires its certificate.
AIOQUIC_PROGRAM_OPTIONS = {
    "http3_server.py": [
        (("-c", "--certificate"), True),
        (("--congestion-control-algorithm",), True),
        (("--host",), True),
        (("--legacy-http",), False),
        (("--port",), True),
        (("-k", "--private-key"), True),
        (("-l", "--secrets-log"), True),
        (("--max-datagram-size",), True),
        (("-q", "--quic-log"), True),
        (("--retry",), False),
        (("-v", "--verbose"), False),
    ],
    "http3_client.py": [
        (("--ca-certs",), True),
        (("--certificate",), True),
        (("--private-key",), True),
        (("--cipher-suites",), True),
        (("--congestion-control-algorithm",), True),
        (("-d", "--data"), True),
        (("-i", "--include"), False),
        (("--insecure",), False),
        (("--key-update",), False),
        (("--legacy-http",), False),
        (("--max-data",), True),
        (("--max-stream-data",), True),
        (("--negotiate-v2",), False),
        (("--output-dir",), True),
        (("-q", "--quic-log"), True),
        (("-l", "--secrets-log"), True),
        (("-s", "--session-ticket"), True),
        (("-v", "--verbose"), False),
        (("--local-port",), True),
        (("--max-datagram-size",), True),
        (("--zero-rtt",), False),
    ],
}


def aioquic_parser(program):
    """Return a parser with the options of an aioquic 1.9.3 example program."""
    parser = argparse.ArgumentParser(prog=program, add_help=False)
    server = program == "http3_server.py"
    if server:
        parser.add_argument("app", nargs="?")
    else:
        parser.add_argument("url", nargs="+")
    for flags, takes_value in AIOQUIC_PROGRAM_OPTIONS[program]:
        if takes_value:
            required = server and "--certificate" in flags
            parser.add_argument(*flags, required=required)
        else:
            parser.add_argument(*flags, action="store_true")
    return parser


def aioquic_options(command):
    """Return the program a run command runs and the options that program reads.

    The program is the interpreter's first argument; the options are those its
    parser reads, without the ones left at their default. An option the program
    does not know fails the assertion; one missing its value, or a server
    without its certificate, fails the parse.
    """
    words = shlex.split(command["command_args"])
    program = posixpath.basename(words[0])
    parsed, unknown = aioquic_parser(program).parse_known_args(words[1:])
    assert unknown == [], unknown
    return words[0], {
        name: value
        for name, value in vars(parsed).items()
        if value not in (None, False)
    }


def _with_aioquic_block(manager, role, change):
    """Apply ``change`` to a copy of an aioquic manager's version config block."""
    implementation = manager.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    change(version_config[role])
    implementation.version_config = version_config


def test_the_aioquic_server_runs_its_example_server_with_the_interpreter(tmp_path):
    server = build(tmp_path, "aioquic", "aioquic")["aioquic_server"]

    command = server.generate_run_command()

    assert command["command_binary"] == AIOQUIC_INTERPRETER
    assert command["working_dir"] == AIOQUIC_EXAMPLES
    assert command["environment"] == AIOQUIC_ENVIRONMENT
    program, options = aioquic_options(command)
    assert program == AIOQUIC_EXAMPLES + "/http3_server.py"
    assert options == AIOQUIC_SERVER_OPTIONS
    assert server.initialize_commands()["run_cmd"] == command


def test_the_aioquic_client_requests_the_server(tmp_path):
    client = build(tmp_path, "aioquic", "aioquic")["aioquic_client"]

    command = client.generate_run_command()

    assert command["command_binary"] == AIOQUIC_INTERPRETER
    assert command["working_dir"] == AIOQUIC_EXAMPLES
    assert command["environment"] == AIOQUIC_ENVIRONMENT
    program, options = aioquic_options(command)
    assert program == AIOQUIC_EXAMPLES + "/http3_client.py"
    assert options == AIOQUIC_CLIENT_OPTIONS
    assert client.initialize_commands()["run_cmd"] == command


def test_an_aioquic_peer_runs_the_client_program(tmp_path):
    client = build(tmp_path, "aioquic", "aioquic")["aioquic_client"]
    client.service_config_to_test.protocol.role = ProtocolRole.PEER

    program, options = aioquic_options(client.generate_run_command())

    assert program == AIOQUIC_EXAMPLES + "/http3_client.py"
    assert options == AIOQUIC_CLIENT_OPTIONS


def test_the_aioquic_fields_feed_their_options(tmp_path):
    managers = build(
        tmp_path,
        "aioquic",
        "aioquic",
        server_fields={
            "verbose": "true",
            "secrets_log": "/app/logs/artifacts/server_keys.log",
            "server_certificate": "/srv/certs/cert.pem",
            "server_private_key": "/srv/certs/key.pem",
        },
        client_fields={
            "verbose": "true",
            "secrets_log": "/app/logs/artifacts/client_keys.log",
            "client_output_dir": "/srv/out",
            "client_insecure": "false",
            "client_legacy_http": "true",
        },
    )

    _, server = aioquic_options(managers["aioquic_server"].generate_run_command())
    _, client = aioquic_options(managers["aioquic_client"].generate_run_command())

    assert server == {
        **AIOQUIC_SERVER_OPTIONS,
        "certificate": "/srv/certs/cert.pem",
        "private_key": "/srv/certs/key.pem",
        "secrets_log": "/app/logs/artifacts/server_keys.log",
        "verbose": True,
    }
    # --insecure is left out; client_legacy_http passes --legacy-http.
    assert client == {
        "url": ["https://aioquic_server:4443/"],
        "output_dir": "/srv/out",
        "secrets_log": "/app/logs/artifacts/client_keys.log",
        "verbose": True,
        "legacy_http": True,
    }


@pytest.mark.parametrize("value", ['""', '"  "'], ids=["empty", "blank"])
def test_an_unfilled_aioquic_path_field_takes_its_default(tmp_path, value):
    managers = build(
        tmp_path,
        "aioquic",
        "aioquic",
        server_fields={
            "server_certificate": value,
            "server_private_key": value,
            "secrets_log": value,
        },
        client_fields={"client_output_dir": value, "secrets_log": value},
    )

    _, server = aioquic_options(managers["aioquic_server"].generate_run_command())
    _, client = aioquic_options(managers["aioquic_client"].generate_run_command())

    assert server == AIOQUIC_SERVER_OPTIONS
    assert client == AIOQUIC_CLIENT_OPTIONS


def test_the_aioquic_certificate_defaults_written_out_name_the_mounted_files(
    tmp_path, warnings_of
):
    # A saved configuration (a model_dump) writes every field, the certificate
    # and key defaults included.
    dumped = AioquicConfig().model_dump()
    server = build(
        tmp_path,
        "aioquic",
        "aioquic",
        server_fields={
            "server_certificate": dumped["server_certificate"],
            "server_private_key": dumped["server_private_key"],
        },
    )["aioquic_server"]
    warnings = warnings_of(server)

    _, options = aioquic_options(server.generate_run_command())

    assert options == AIOQUIC_SERVER_OPTIONS
    assert warnings == []


@pytest.mark.parametrize(
    ("fields", "certificate", "private_key", "warned"),
    [
        (
            {"server_certificate": "/srv/certs/cert.pem"},
            "/srv/certs/cert.pem",
            "/opt/certs/key.pem",
            True,
        ),
        (
            {"server_private_key": "/srv/certs/key.pem"},
            "/opt/certs/cert.pem",
            "/srv/certs/key.pem",
            True,
        ),
        (
            {
                "server_certificate": "/srv/certs/cert.pem",
                "server_private_key": "/srv/certs/key.pem",
            },
            "/srv/certs/cert.pem",
            "/srv/certs/key.pem",
            False,
        ),
        # Another spelling of a default names the same mounted file: the pair
        # is unchanged, and the value is passed as written.
        (
            {"server_certificate": "/opt/certs/./cert.pem"},
            "/opt/certs/./cert.pem",
            "/opt/certs/key.pem",
            False,
        ),
        (
            {"server_private_key": "/opt/certs//key.pem"},
            "/opt/certs/cert.pem",
            "/opt/certs//key.pem",
            False,
        ),
        (
            {
                "server_certificate": "/opt/certs/./cert.pem",
                "server_private_key": "/srv/certs/key.pem",
            },
            "/opt/certs/./cert.pem",
            "/srv/certs/key.pem",
            True,
        ),
    ],
    ids=[
        "certificate-only",
        "key-only",
        "both",
        "certificate-default-spelled-otherwise",
        "key-default-spelled-otherwise",
        "key-only-beside-a-default-spelled-otherwise",
    ],
)
def test_an_aioquic_certificate_set_without_its_key_is_warned_not_refused(
    tmp_path, warnings_of, fields, certificate, private_key, warned
):
    """Exactly one certificate field off its default warns; none is refused.

    Paths are compared as normalised paths, so another spelling of a default
    path counts as the default. The ``both`` row is a guard: it passes on
    any manager code that passes both configured paths and stays silent when
    neither field is left at its default.
    """
    server = build(tmp_path, "aioquic", "aioquic", server_fields=fields)[
        "aioquic_server"
    ]
    warnings = warnings_of(server)

    _, options = aioquic_options(server.generate_run_command())

    assert (options["certificate"], options["private_key"]) == (
        certificate,
        private_key,
    )
    expected = [
        f"aioquic_server: only one of server_certificate ({certificate!r}) and "
        f"server_private_key ({private_key!r}) differs from its default; the "
        "server may load a certificate and a key that are not a pair"
    ]
    assert warnings == (expected if warned else [])


def _legacy_http_count(command):
    """Return how often a run command passes --legacy-http."""
    return shlex.split(command["command_args"]).count("--legacy-http")


@pytest.mark.parametrize(
    ("legacy_http", "count"),
    [(None, 1), ("true", 1), ("false", 0)],
    ids=["unset", "true", "false"],
)
@pytest.mark.parametrize("version", ["rfc9000", None])
@pytest.mark.parametrize(
    "role", [ProtocolRole.CLIENT, ProtocolRole.PEER], ids=["client", "peer"]
)
def test_client_legacy_http_decides_the_aioquic_clients_legacy_http(
    tmp_path, role, version, legacy_http, count
):
    """The client passes --legacy-http once when the field is true or unset.

    The four ``unset`` rows are guards: the field's default and the client
    block both pass --legacy-http, so they pass whether the field or the
    block decides, as long as the option is passed once.
    """
    # The client block passes --legacy-http too; the field decides whether the
    # client passes it, and it is passed once.
    fields = {} if legacy_http is None else {"client_legacy_http": legacy_http}
    client = build(
        tmp_path, "aioquic", "aioquic", client_fields=fields, version=version
    )["aioquic_client"]
    client.service_config_to_test.protocol.role = role
    if version is None:
        # The defaults used without a version config
        client.service_config_to_test.implementation.version_config = {}

    command = client.generate_run_command()

    assert _legacy_http_count(command) == count
    expected = dict(AIOQUIC_CLIENT_OPTIONS)
    if not count:
        del expected["legacy_http"]
    assert aioquic_options(command)[1] == expected


def test_a_false_client_legacy_http_keeps_the_client_blocks_other_parameters(
    tmp_path,
):
    client = build(
        tmp_path, "aioquic", "aioquic", client_fields={"client_legacy_http": "false"}
    )["aioquic_client"]
    _with_aioquic_block(
        client,
        "client",
        lambda block: _set(
            block,
            "protocol.additional_parameters",
            "--legacy-http --max-data 1000 --legacy-http",
        ),
    )

    command = client.generate_run_command()

    assert _legacy_http_count(command) == 0
    assert aioquic_options(command)[1]["max_data"] == "1000"


def test_the_aioquic_servers_block_decides_its_legacy_http(tmp_path):
    """The server's --legacy-http comes from its own block, never the field.

    A guard: it pins that the server ignores client_legacy_http, which no
    server code reads.
    """
    # The server has no field of its own; client_legacy_http is the client's.
    server = build(
        tmp_path, "aioquic", "aioquic", server_fields={"client_legacy_http": "false"}
    )["aioquic_server"]

    assert _legacy_http_count(server.generate_run_command()) == 1


@pytest.mark.parametrize("value", ['""', '"  "'], ids=["empty", "blank"])
def test_an_unfilled_aioquic_python_path_takes_its_default(
    tmp_path, warnings_of, value
):
    managers = build(
        tmp_path,
        "aioquic",
        "aioquic",
        server_fields={"python_path": value},
        client_fields={"python_path": value},
    )
    for name, manager in managers.items():
        warnings = warnings_of(manager)

        command = manager.generate_run_command()

        assert command["environment"] == AIOQUIC_ENVIRONMENT, name
        assert warnings == [], name


@pytest.mark.parametrize(
    "value",
    [
        "/a b",
        "/x\ty",
        "/x;y",
        "/x'y",
        '/x"y',
        "/x$y",
        "/x`y",
        "/x&y",
        "/x|y",
        "/x<y",
        "/x>y",
        "/x(y",
        "/x)y",
    ],
    ids=[
        "space",
        "tab",
        "semicolon",
        "single-quote",
        "double-quote",
        "dollar",
        "backquote",
        "ampersand",
        "pipe",
        "less-than",
        "greater-than",
        "open-parenthesis",
        "close-parenthesis",
    ],
)
def test_an_aioquic_python_path_with_a_shell_character_falls_back_with_a_warning(
    tmp_path, warnings_of, value
):
    managers = build(
        tmp_path,
        "aioquic",
        "aioquic",
        server_fields={"python_path": json.dumps(value)},
        client_fields={"python_path": json.dumps(value)},
    )
    for name, manager in managers.items():
        warnings = warnings_of(manager)

        command = manager.generate_run_command()

        assert command["environment"] == AIOQUIC_ENVIRONMENT, name
        assert warnings == [
            f"{name}: the configuration's python_path {value!r} holds whitespace, "
            "a quote or a shell character; the default '/opt/aioquic' applies"
        ]


def test_a_plain_aioquic_python_path_is_exported_as_it_stands(tmp_path, warnings_of):
    """A python_path with no refused character is exported as written.

    A guard, the control of the refusal rows: it passes on any manager code
    that exports a plain configured python_path without a warning.
    """
    managers = build(
        tmp_path,
        "aioquic",
        "aioquic",
        server_fields={"python_path": "/srv/aioquic:/srv/lib"},
        client_fields={"python_path": "/srv/aioquic:/srv/lib"},
    )
    for name, manager in managers.items():
        warnings = warnings_of(manager)

        command = manager.generate_run_command()

        assert command["environment"] == {
            "PYTHONPATH": "/srv/aioquic:/srv/lib",
            "PYTHONUNBUFFERED": "1",
        }, name
        assert warnings == [], name


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_rfc9000_aioquic_blocks_render_without_a_warning(
    tmp_path, warnings_of, role
):
    manager = build(tmp_path, "aioquic", "aioquic")[f"aioquic_{role}"]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command["command_binary"] == AIOQUIC_INTERPRETER
    assert warnings == []


def test_without_a_version_aioquic_uses_the_rfc9000_defaults(tmp_path, warnings_of):
    # Without protocol.version the version config is rfc9000's; without that
    # one, the plugin's own defaults render the same command.
    managers = build(tmp_path, "aioquic", "aioquic", version=None)
    rfc9000 = yaml.safe_load((AIOQUIC / "version_configs" / "rfc9000.yaml").read_text())
    for name, expected in (
        ("aioquic_server", AIOQUIC_SERVER_OPTIONS),
        ("aioquic_client", AIOQUIC_CLIENT_OPTIONS),
    ):
        manager = managers[name]
        implementation = manager.service_config_to_test.implementation
        assert implementation.version_config == rfc9000
        implementation.version_config = {}
        warnings = warnings_of(manager)

        command = manager.generate_run_command()

        assert command["command_binary"] == AIOQUIC_INTERPRETER, name
        assert aioquic_options(command)[1] == expected, name
        assert warnings == []
        # The same command as the rfc9000 version config's.
        implementation.version_config = rfc9000
        assert manager.generate_run_command() == command, name


def test_an_aioquic_version_config_block_is_used_as_it_stands(tmp_path):
    server = build(tmp_path, "aioquic", "aioquic")["aioquic_server"]
    _with_aioquic_block(
        server,
        "server",
        lambda block: block.update(
            {
                "protocol": {"additional_parameters": "--retry"},
                "binary": {
                    "interpreter": "/usr/bin/python3.12",
                    "dir": "/srv/aioquic",
                    "name": "server.py",
                },
                "network": {"host": "::", "port": 5443},
            }
        ),
    )

    command = server.generate_run_command()

    assert command["command_binary"] == "/usr/bin/python3.12"
    assert command["working_dir"] == "/srv/aioquic"
    words = shlex.split(command["command_args"])
    assert words[0] == "/srv/aioquic/server.py"
    parsed, unknown = aioquic_parser("http3_server.py").parse_known_args(words[1:])
    assert unknown == []
    assert (parsed.host, parsed.port, parsed.retry, parsed.legacy_http) == (
        "::",
        "5443",
        True,
        False,
    )


@pytest.mark.parametrize(
    ("change", "keys"),
    [
        (
            lambda block: _drop(block, "binary"),
            ["binary.interpreter", "binary.dir", "binary.name"],
        ),
        (lambda block: _drop(block, "binary.interpreter"), ["binary.interpreter"]),
        (lambda block: _set(block, "binary.interpreter", ""), ["binary.interpreter"]),
        # The binary's pieces are rendered unquoted: only non-empty text holding
        # no whitespace is usable.
        (
            lambda block: _set(block, "binary.interpreter", "/usr/bin/env python3"),
            ["binary.interpreter"],
        ),
        # The interpreter is the binary the entrypoint checks with ldd, which
        # needs a path to it.
        (
            lambda block: _set(block, "binary.interpreter", "python3"),
            ["binary.interpreter"],
        ),
        (
            lambda block: _set(block, "binary.interpreter", "bin/python3"),
            ["binary.interpreter"],
        ),
        (lambda block: _set(block, "binary.name", 0), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "  "), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "my server.py"), ["binary.name"]),
        (lambda block: _set(block, "binary.dir", ["/opt"]), ["binary.dir"]),
        (
            lambda block: _set(block, "binary", "http3_server.py"),
            ["binary.interpreter", "binary.dir", "binary.name"],
        ),
        (lambda block: _set(block, "network", {}), ["network.port", "network.host"]),
        (lambda block: _set(block, "network.port", 0), ["network.port"]),
        (lambda block: _set(block, "network.port", "quic"), ["network.port"]),
        (lambda block: _set(block, "network.port", True), ["network.port"]),
        (lambda block: _set(block, "network.port", 65536), ["network.port"]),
        # The address is one word: non-empty text holding no whitespace.
        (lambda block: _set(block, "network.host", False), ["network.host"]),
        (lambda block: _set(block, "network.host", []), ["network.host"]),
        (lambda block: _set(block, "network.host", {}), ["network.host"]),
        (lambda block: _set(block, "network.host", " "), ["network.host"]),
    ],
    ids=[
        "no-binary",
        "no-interpreter",
        "empty-interpreter",
        "spaced-interpreter",
        "bare-interpreter",
        "relative-interpreter",
        "zero-name",
        "blank-name",
        "spaced-name",
        "list-dir",
        "text-binary",
        "network-empty",
        "zero-port",
        "word-port",
        "boolean-port",
        "port-above-65535",
        "false-host",
        "list-host",
        "mapping-host",
        "blank-host",
    ],
)
def test_a_partial_aioquic_server_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, keys
):
    server = build(tmp_path, "aioquic", "aioquic")["aioquic_server"]
    expected = server.generate_run_command()
    _with_aioquic_block(server, "server", change)
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert command == expected
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert "aioquic_server" in message


def _without_interpreter_name_and_network(block):
    """Drop the interpreter, the program's name and the network from a block."""
    _drop(block, "binary.interpreter")
    _drop(block, "binary.name")
    _drop(block, "network")


@pytest.mark.parametrize(
    ("change", "keys"),
    [
        (
            _without_interpreter_name_and_network,
            ["binary.interpreter", "binary.name", "network.port"],
        ),
    ],
    ids=["no-interpreter-name-or-network"],
)
def test_a_partial_aioquic_client_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, keys
):
    """A client block's missing piece comes from the client's defaults.

    A guard: it passes on any manager code that fills a client block's
    missing pieces from the client's own defaults, never the server's.
    """
    client = build(tmp_path, "aioquic", "aioquic")["aioquic_client"]
    expected = client.generate_run_command()
    _with_aioquic_block(client, "client", change)
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert command == expected
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert "aioquic_client" in message


@pytest.mark.parametrize("value", ["--retry '", 10, 0, False, [], {}])
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_aioquic_additional_parameters_names_the_service_and_the_value(
    tmp_path, role, value
):
    manager = build(tmp_path, "aioquic", "aioquic")[f"aioquic_{role}"]
    _with_aioquic_block(
        manager,
        role,
        lambda block: _set(block, "protocol.additional_parameters", value),
    )

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"aioquic_{role}" in message
    assert f"{role} additional_parameters {value!r}" in message


@pytest.mark.parametrize("value", ["--legacy-http", ["--legacy-http"], 0])
def test_an_aioquic_protocol_that_is_not_a_mapping_names_the_service_and_the_value(
    tmp_path, value
):
    server = build(tmp_path, "aioquic", "aioquic")["aioquic_server"]
    _with_aioquic_block(server, "server", lambda block: _set(block, "protocol", value))

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "aioquic_server" in message
    assert f"server protocol {value!r} is not a mapping" in message


def render_entrypoint(tmp_path, manager, peers):
    """Render a manager's entrypoint the way the compose environment does.

    Args:
        tmp_path: A directory for the render.
        manager: The service manager whose entrypoint is rendered.
        peers: The managers of the experiment's other services.

    Returns:
        The rendered entrypoint's text.
    """
    out = tmp_path / "render"
    out.mkdir()
    events = EventManager()
    environment = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    environment.services_managers = [manager, *peers]
    environment.initialize(None, out, events, None)
    script = out / "entrypoint.sh"
    environment.generate_entrypoint_with_structured_args(
        manager,
        {"output_dir": str(out), "log_dir": str(out / "logs")},
        "run_timestamp",
        script,
        out / "entrypoint_template.sh",
    )
    return script.read_bytes().decode()


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_aioquic_command_reaches_the_entrypoint_with_its_interpreter(
    tmp_path, role
):
    # The text the entrypoint runs; what bash -c makes of it in the image is
    # read when the image runs.
    managers = build(tmp_path, "aioquic", "aioquic")
    manager = managers.pop(f"aioquic_{role}")
    command = manager.generate_run_command()

    lines = render_entrypoint(tmp_path, manager, list(managers.values())).split("\n")

    ldd = (
        f'ldd {AIOQUIC_INTERPRETER} >> "$RUNTIME_DIR/ldd_output.log" '
        '2>> "$RUNTIME_DIR/ldd_error.log"'
    )
    assert lines.count(ldd) == 1
    assert f'FULL_CMD="{AIOQUIC_INTERPRETER} {command["command_args"]}"' in lines
    for name, value in AIOQUIC_ENVIRONMENT.items():
        assert f'export {name}="{value}"' in lines


def aioquic_clone_run(name):
    """Return the aioquic build file's RUN instruction that clones aioquic."""
    steps = instructions(AIOQUIC / name)
    return steps[first_run(steps, 'git clone -- "${SOURCE_REPOSITORY}" aioquic')]


def test_the_aioquic_version_config_pins_a_release_tag():
    # 1.9.3 installs on the base image's Python 3.10; the releases from 1.4.0
    # to 1.9.0 need Python 3.11. The tag is the VERSION the build checks out.
    config = yaml.safe_load((AIOQUIC / "version_configs" / "rfc9000.yaml").read_text())

    assert config["commit"] == "1.9.3"
    assert "dependencies" not in config


@pytest.mark.parametrize("name", AIOQUIC_DOCKERFILES)
def test_the_aioquic_build_file_text_installs_what_the_example_programs_import(
    name,
):
    # requirements/examples.txt names the packages the two example programs
    # import (wsproto; starlette and jinja2 for the server's demo app).
    run = " ".join(aioquic_clone_run(name).split())

    assert "git checkout ${VERSION}" in run
    assert "pip install -e . -r requirements/examples.txt" in run
    assert run.index("git checkout ${VERSION}") < run.index("pip install")


def pyenv_install_roots(steps):
    """Return the pyenv roots the RUNs that ``pyenv install`` export, in order.

    Each such RUN exports PYENV_ROOT as one of its ``&&`` commands before it
    installs; the same text inside its ``echo ... >> ~/.bashrc`` lines is
    data, not a command, and is not read. ``$HOME`` is expanded as root's
    home: the base images name no USER, so their steps run as root.
    """
    roots = []
    for step in steps:
        if not step.startswith("RUN ") or "pyenv install" not in step:
            continue
        for command in step[len("RUN ") :].split("&&"):
            words = shlex.split(command)
            if words[:1] == ["export"] and words[1].startswith("PYENV_ROOT="):
                root = words[1][len("PYENV_ROOT=") :]
                roots.append(re.sub(r"\$\{?HOME\}?", "/root", root))
    return roots


@pytest.mark.parametrize("name", AIOQUIC_DOCKERFILES)
def test_the_aioquic_build_file_text_links_the_interpreter_the_commands_run(
    tmp_path, name
):
    """The link names the Python the base images' pyenv installs.

    The pyenv root is the one each base install RUN exports before
    ``pyenv install``, which decides where that Python lands; the later
    ``ENV PYENV_ROOT`` line must name the same root. A guard on the build
    files' text: it passes on any manager code that runs the linked
    interpreter.
    """
    managers = build(tmp_path, "aioquic", "aioquic")
    steps = instructions(AIOQUIC / name)
    link_runs = [step for step in steps if step.startswith("RUN ") and "ln -s" in step]
    base_files = [
        QUIC_IUTS.parents[1] / base for base in ("Dockerfile", "Dockerfile.buildkit")
    ]
    base_texts = [base.read_text() for base in base_files]
    # The base image's Python: pyenv installs it, and pip installs aioquic for it.
    versions = {
        version
        for text in base_texts
        for version in re.findall(r"pyenv install (\d+\.\d+\.\d+)", text)
    }
    # Where pyenv installs it: the root each install RUN exports.
    install_roots = [
        root for base in base_files for root in pyenv_install_roots(instructions(base))
    ]
    # The pyenv root the base images set for every later step.
    env_roots = {
        root
        for text in base_texts
        for root in re.findall(r"^ENV PYENV_ROOT=(\S+)$", text, re.MULTILINE)
    }

    assert len(link_runs) == 1
    assert len(versions) == 1
    # No USER instruction in the base files: their install RUNs run as root,
    # whose $HOME is /root.
    for text in base_texts:
        assert not re.findall(r"^\s*USER\s", text, re.MULTILINE | re.IGNORECASE)
    # Two stages in each base file install Python.
    assert len(install_roots) == 4
    assert len(set(install_roots)) == 1
    assert env_roots == set(install_roots)
    [version] = versions
    [root] = set(install_roots)
    minor = ".".join(version.split(".")[:2])
    target = f"{root}/versions/{version}/bin/python{minor}"
    assert " ".join(link_runs[0].split()) == (
        f"RUN ln -s {target} {AIOQUIC_INTERPRETER}"
    )
    assert steps.index(link_runs[0]) > steps.index(aioquic_clone_run(name))
    for manager in managers.values():
        assert manager.generate_run_command()["command_binary"] == AIOQUIC_INTERPRETER


@pytest.mark.parametrize("name", AIOQUIC_DOCKERFILES)
def test_the_aioquic_build_file_text_carries_no_picotls_step(name):
    # aioquic uses no picotls; the dependency loop and its Perl modules were
    # picoquic's.
    text = (AIOQUIC / name).read_text()

    assert "picotls" not in text.lower()
    assert "jq -c" not in text
    assert "perl -MCPAN" not in text


# --- quiche --------------------------------------------------------------------

QUICHE = QUIC_IUTS / "quiche"
QUICHE_DOCKERFILES = ["Dockerfile", "Dockerfile.buildkit"]
QUICHE_TREE = "/opt/quiche"
# quiche-server and quiche-client are binaries of quiche's apps package (not
# examples), which cargo writes to the workspace root's target/debug/ in its
# default dev profile.
QUICHE_SERVER = "/opt/quiche/target/debug/quiche-server"
QUICHE_CLIENT = "/opt/quiche/target/debug/quiche-client"
# The directory the server serves, which the image makes and writes the
# object the client requests into.
QUICHE_ROOT = "/var/www"
QUICHE_COMMIT = "4bda0917dd5aa535f39214063ee85c2cad00ceb2"
# The options each command passes, as its program parses them (the options
# left at their default are left out).
QUICHE_SERVER_OPTIONS = {
    "listen": "0.0.0.0:4443",
    "cert": "/opt/certs/cert.pem",
    "key": "/opt/certs/key.pem",
    "root": QUICHE_ROOT,
    "early_data": True,
    "no_retry": True,
    "no_grease": True,
}
QUICHE_CLIENT_OPTIONS = {
    "url": ["https://quiche_server:4443/index.html"],
    "method": "GET",
    "wire_version": "00000001",
    "no_verify": True,
    "dump_json": True,
    "requests": "5",
}

# The options of quiche-server and quiche-client at the pinned commit
# (apps/src/args.rs's docopt usage texts), as (flags, takes a value).
# docopt makes either program exit on any other option, or on an option
# missing its value. The client takes the URLs it requests as positional
# arguments, the first naming the server. -H may be given more than once: its
# line in the client's usage, "-H --header HEADER ...   Add a request header."
# (apps/src/args.rs:219), ends its argument with "...", which docopt-rs 1.x
# reads as a repeating option (src/parse.rs's option-description pattern), and
# the client reads every value given with get_vec("--header")
# (args.rs:270-271).
QUICHE_PROGRAM_OPTIONS = {
    "quiche-server": [
        (("--listen",), True),
        (("--cert",), True),
        (("--key",), True),
        (("--root",), True),
        (("--index",), True),
        (("--name",), True),
        (("--max-data",), True),
        (("--max-window",), True),
        (("--max-stream-data",), True),
        (("--max-stream-window",), True),
        (("--max-streams-bidi",), True),
        (("--max-streams-uni",), True),
        (("--idle-timeout",), True),
        (("--dump-packets",), True),
        (("--early-data",), False),
        (("--no-retry",), False),
        (("--no-grease",), False),
        (("--http-version",), True),
        (("--dgram-proto",), True),
        (("--dgram-count",), True),
        (("--dgram-data",), True),
        (("--cc-algorithm",), True),
        (("--disable-hystart",), False),
    ],
    "quiche-client": [
        (("--method",), True),
        (("--body",), True),
        (("--max-data",), True),
        (("--max-window",), True),
        (("--max-stream-data",), True),
        (("--max-stream-window",), True),
        (("--max-streams-bidi",), True),
        (("--max-streams-uni",), True),
        (("--idle-timeout",), True),
        (("--wire-version",), True),
        (("--http-version",), True),
        (("--early-data",), False),
        (("--dgram-proto",), True),
        (("--dgram-count",), True),
        (("--dgram-data",), True),
        (("--dump-packets",), True),
        (("--dump-responses",), True),
        (("--dump-json",), False),
        (("--max-json-payload",), True),
        (("--connect-to",), True),
        (("--no-verify",), False),
        (("--no-grease",), False),
        (("--cc-algorithm",), True),
        (("--disable-hystart",), False),
        (("-H", "--header"), True),
        (("-n", "--requests"), True),
        (("--session-file",), True),
    ],
}


def quiche_parser(program):
    """Return a parser with the options of a pinned quiche program.

    Unlike argparse's default, docopt's options are matched whole here: an
    abbreviated option fails the parse.
    """
    parser = argparse.ArgumentParser(prog=program, add_help=False, allow_abbrev=False)
    if program == "quiche-client":
        parser.add_argument("url", nargs="+")
    for flags, takes_value in QUICHE_PROGRAM_OPTIONS[program]:
        if not takes_value:
            parser.add_argument(*flags, action="store_true")
        elif "--header" in flags:
            parser.add_argument(*flags, action="append")
        else:
            parser.add_argument(*flags)
    return parser


def quiche_options(command):
    """Return the options a quiche run command's program reads.

    The program is the command's binary; the options are those its parser
    reads, without the ones left at their default. An option the program does
    not know fails the assertion; one missing its value fails the parse.
    """
    program = posixpath.basename(command["command_binary"])
    parsed, unknown = quiche_parser(program).parse_known_args(
        shlex.split(command["command_args"])
    )
    assert unknown == [], unknown
    return {
        name: value
        for name, value in vars(parsed).items()
        if value not in (None, False)
    }


def _with_quiche_block(manager, role, change):
    """Apply ``change`` to a copy of a quiche manager's version config block."""
    implementation = manager.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    change(version_config[role])
    implementation.version_config = version_config


def test_the_quiche_server_runs_its_built_server_binary(tmp_path):
    server = build(tmp_path, "quiche", "quiche")["quiche_server"]

    command = server.generate_run_command()

    assert command["command_binary"] == QUICHE_SERVER
    assert command["working_dir"] == QUICHE_TREE
    assert command["environment"] == {}
    assert quiche_options(command) == QUICHE_SERVER_OPTIONS
    assert server.initialize_commands()["run_cmd"] == command


def test_the_quiche_client_requests_the_server(tmp_path):
    client = build(tmp_path, "quiche", "quiche")["quiche_client"]

    command = client.generate_run_command()

    assert command["command_binary"] == QUICHE_CLIENT
    assert command["working_dir"] == QUICHE_TREE
    assert command["environment"] == {}
    assert quiche_options(command) == QUICHE_CLIENT_OPTIONS
    assert client.initialize_commands()["run_cmd"] == command


def test_a_quiche_peer_runs_the_client_binary(tmp_path):
    client = build(tmp_path, "quiche", "quiche")["quiche_client"]
    client.service_config_to_test.protocol.role = ProtocolRole.PEER

    command = client.generate_run_command()

    assert command["command_binary"] == QUICHE_CLIENT
    assert quiche_options(command) == QUICHE_CLIENT_OPTIONS


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_quiche_service_keeps_its_rust_environment(tmp_path, role):
    # RUST_LOG and RUST_BACKTRACE reach the container through the manager's
    # environments, not through the run command's.
    manager = build(tmp_path, "quiche", "quiche")[f"quiche_{role}"]

    assert manager.environments["RUST_LOG"] == "info"
    assert manager.environments["RUST_BACKTRACE"] == "1"
    assert manager.environments["ROLE"] == role


def test_the_quiche_fields_feed_their_options(tmp_path):
    managers = build(
        tmp_path,
        "quiche",
        "quiche",
        server_fields={"root": "/srv/www", "early_data": "false"},
        client_fields={
            "method": "POST",
            "body": "/srv/body.json",
            "headers": "{X-Test: one, Accept: '*/*'}",
        },
    )

    server = quiche_options(managers["quiche_server"].generate_run_command())
    client = quiche_options(managers["quiche_client"].generate_run_command())

    # --early-data is left out.
    assert server == {
        "listen": "0.0.0.0:4443",
        "cert": "/opt/certs/cert.pem",
        "key": "/opt/certs/key.pem",
        "root": "/srv/www",
        "no_retry": True,
        "no_grease": True,
    }
    assert client == {
        **QUICHE_CLIENT_OPTIONS,
        "method": "POST",
        "body": "/srv/body.json",
        "header": ["X-Test: one", "Accept: */*"],
    }


@pytest.mark.parametrize(
    "value", ['""', '"  "', "null"], ids=["empty", "blank", "null"]
)
def test_an_unfilled_quiche_path_field_takes_its_default(tmp_path, value):
    managers = build(
        tmp_path,
        "quiche",
        "quiche",
        server_fields={"root": value},
        client_fields={"method": value, "body": value},
    )

    server = quiche_options(managers["quiche_server"].generate_run_command())
    client = quiche_options(managers["quiche_client"].generate_run_command())

    assert server == QUICHE_SERVER_OPTIONS
    assert client == QUICHE_CLIENT_OPTIONS


@pytest.mark.parametrize(
    ("value", "early_data"),
    [
        ("null", True),
        # An empty or blank text is unset, as for root, method and body. The
        # blank row is a guard: a blank text was already read as set.
        ('""', True),
        ('"  "', True),
        # Guards: these rows pin values whose reading the empty, blank and
        # null rows must not change.
        ("true", True),
        ("false", False),
        ("0", False),
        ("[]", False),
        ("{}", False),
        # Quoted, false is text: early data stays on.
        ('"false"', True),
    ],
    ids=[
        "null",
        "empty",
        "blank",
        "true",
        "false",
        "zero",
        "list",
        "mapping",
        "quoted-false",
    ],
)
def test_the_quiche_server_takes_early_data_unless_early_data_is_false(
    tmp_path, value, early_data
):
    managers = build(tmp_path, "quiche", "quiche", server_fields={"early_data": value})

    server = quiche_options(managers["quiche_server"].generate_run_command())

    assert server.get("early_data", False) is early_data


def test_a_quiche_field_holding_a_dollar_sign_is_not_passed(tmp_path, warnings_of):
    # The entrypoint writes the command inside FULL_CMD="...", where a dollar
    # sign would expand, though the command quotes each field.
    managers = build(
        tmp_path,
        "quiche",
        "quiche",
        server_fields={"root": "/srv/$HOME"},
        client_fields={
            "method": "GET$X",
            "body": "/srv/$id",
            "headers": "{X-Home: a$HOME, X-Kept: one, X-$id: two}",
        },
    )
    server, client = managers["quiche_server"], managers["quiche_client"]
    # The two managers log through one logger.
    warnings = warnings_of(server)

    server_options = quiche_options(server.generate_run_command())
    client_options = quiche_options(client.generate_run_command())

    server_warnings = [line for line in warnings if line.startswith("quiche_server:")]
    client_warnings = [line for line in warnings if line.startswith("quiche_client:")]
    # root and method take their defaults; body and each such header are left
    # out.
    assert server_options == QUICHE_SERVER_OPTIONS
    assert client_options == {**QUICHE_CLIENT_OPTIONS, "header": ["X-Kept: one"]}
    assert len(warnings) == 5
    assert len(server_warnings) == 1
    assert "configuration's root " in server_warnings[0]
    assert len(client_warnings) == 4
    for field, message in zip(
        ["method", "body", "headers", "headers"], client_warnings
    ):
        assert f"configuration's {field} " in message
    assert "X-Home" in client_warnings[2]
    assert "X-$id" in client_warnings[3]


def test_a_quiche_field_holding_a_backquote_reaches_the_entrypoint_as_written(
    tmp_path, warnings_of
):
    # The entrypoint escapes a backslash, a double quote and a backquote before
    # it writes the command inside FULL_CMD="...", so there a backquote does
    # not expand: each field holding one is passed as written.
    managers = build(
        tmp_path,
        "quiche",
        "quiche",
        server_fields={"root": '"/srv/a`b"'},
        client_fields={
            "method": '"GET`X"',
            "body": '"/srv/`id`"',
            "headers": "{X-Note: 'a`b'}",
        },
    )
    server = managers.pop("quiche_server")
    client = managers.pop("quiche_client")
    warnings = warnings_of(server)
    server_command = server.generate_run_command()
    client_command = client.generate_run_command()

    lines = render_entrypoint(tmp_path, client, [server]).split("\n")

    assert quiche_options(server_command) == {
        **QUICHE_SERVER_OPTIONS,
        "root": "/srv/a`b",
    }
    assert quiche_options(client_command) == {
        **QUICHE_CLIENT_OPTIONS,
        "method": "GET`X",
        "body": "/srv/`id`",
        "header": ["X-Note: a`b"],
    }
    assert warnings == []
    escaped = client_command["command_args"].replace("`", "\\`")
    assert f'FULL_CMD="{QUICHE_CLIENT} {escaped}"' in lines


# The configuration fields quiche's run command does not read: the server's
# address and port come from the version config, and the pinned programs
# have no option for the others but --session-file, which the command does
# not pass.
QUICHE_UNREAD_FIELDS = [
    ("listen", '"0.0.0.0:5443"'),
    ("max_field_section_size", "16384"),
    ("cid_len", "8"),
    ("http3", "true"),
    ("output", "/srv/out"),
    ("session_file", "/srv/session"),
    ("connect_timeout", "5"),
]


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quiche_field_the_command_does_not_read_is_named_in_a_warning(
    tmp_path, warnings_of, role
):
    fields = dict(QUICHE_UNREAD_FIELDS)
    managers = build(
        tmp_path, "quiche", "quiche", server_fields=fields, client_fields=fields
    )
    manager = managers[f"quiche_{role}"]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (
        quiche_options(command)
        == {
            "server": QUICHE_SERVER_OPTIONS,
            "client": QUICHE_CLIENT_OPTIONS,
        }[role]
    )
    assert len(warnings) == len(QUICHE_UNREAD_FIELDS)
    for (field, _), message in zip(QUICHE_UNREAD_FIELDS, warnings):
        assert f"quiche_{role}" in message
        assert f"configuration's {field} " in message
    reasons = dict(zip([field for field, _ in QUICHE_UNREAD_FIELDS], warnings))
    # listen's reason names where each role's address comes from; http3's and
    # output's name the pinned programs' nearby options.
    assert "network.host" in reasons["listen"]
    assert "protocol.target" in reasons["listen"]
    assert "--http-version" in reasons["http3"]
    assert "--dump-responses" in reasons["output"]


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_null_quiche_field_the_command_does_not_read_is_not_warned(
    tmp_path, warnings_of, role
):
    # A guard: it bounds the warning above to fields that are set.
    fields = {field: "null" for field, _ in QUICHE_UNREAD_FIELDS}
    managers = build(
        tmp_path, "quiche", "quiche", server_fields=fields, client_fields=fields
    )
    manager = managers[f"quiche_{role}"]
    warnings = warnings_of(manager)

    manager.generate_run_command()

    assert warnings == []


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_rfc9000_quiche_blocks_render_without_a_warning(
    tmp_path, warnings_of, role
):
    manager = build(tmp_path, "quiche", "quiche")[f"quiche_{role}"]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (
        command["command_binary"]
        == {
            "server": QUICHE_SERVER,
            "client": QUICHE_CLIENT,
        }[role]
    )
    assert warnings == []


def test_without_a_version_quiche_uses_the_rfc9000_defaults(tmp_path, warnings_of):
    # Without protocol.version the version config is rfc9000's; without that
    # one, the plugin's own defaults render the same command.
    managers = build(tmp_path, "quiche", "quiche", version=None)
    rfc9000 = yaml.safe_load((QUICHE / "version_configs" / "rfc9000.yaml").read_text())
    for name, binary, expected in (
        ("quiche_server", QUICHE_SERVER, QUICHE_SERVER_OPTIONS),
        ("quiche_client", QUICHE_CLIENT, QUICHE_CLIENT_OPTIONS),
    ):
        manager = managers[name]
        implementation = manager.service_config_to_test.implementation
        assert implementation.version_config == rfc9000
        implementation.version_config = {}
        warnings = warnings_of(manager)

        command = manager.generate_run_command()

        assert command["command_binary"] == binary, name
        assert quiche_options(command) == expected, name
        assert warnings == []
        # The same command as the rfc9000 version config's.
        implementation.version_config = rfc9000
        assert manager.generate_run_command() == command, name


def test_a_quiche_version_config_block_is_used_as_it_stands(tmp_path):
    server = build(tmp_path, "quiche", "quiche")["quiche_server"]
    _with_quiche_block(
        server,
        "server",
        lambda block: block.update(
            {
                "protocol": {"additional_parameters": "--idle-timeout 5000"},
                "binary": {"dir": "/srv/quiche/", "name": "bin/../quiche-server"},
                "network": {"host": "10.0.0.5", "port": 5443},
            }
        ),
    )

    command = server.generate_run_command()

    assert command["command_binary"] == "/srv/quiche/quiche-server"
    assert command["working_dir"] == "/srv/quiche"
    assert quiche_options(command) == {
        "listen": "10.0.0.5:5443",
        "cert": "/opt/certs/cert.pem",
        "key": "/opt/certs/key.pem",
        "root": QUICHE_ROOT,
        "early_data": True,
        "idle_timeout": "5000",
    }


@pytest.mark.parametrize(
    ("directory", "working_dir"),
    [
        ("/srv/quiche/", "/srv/quiche"),
        ("/srv//quiche/./", "/srv/quiche"),
        ("/srv/x/../quiche", "/srv/quiche"),
        # POSIX path rules keep exactly two leading slashes; Linux reads them
        # as one.
        ("//srv/quiche", "/srv/quiche"),
        ("///srv/quiche", "/srv/quiche"),
    ],
)
def test_the_quiche_working_directory_is_normalised(tmp_path, directory, working_dir):
    server = build(tmp_path, "quiche", "quiche")["quiche_server"]
    _with_quiche_block(
        server, "server", lambda block: _set(block, "binary.dir", directory)
    )

    command = server.generate_run_command()

    assert command["working_dir"] == working_dir
    assert command["command_binary"] == working_dir + "/target/debug/quiche-server"


@pytest.mark.parametrize(
    ("name", "command_binary"),
    [
        ("../x", "/opt/x"),
        ("../quiche2/bin", "/opt/quiche2/bin"),
    ],
    ids=["sibling-name", "name-in-a-sibling-directory"],
)
def test_a_quiche_binary_name_beside_its_directory_is_kept(
    tmp_path, warnings_of, name, command_binary
):
    # A guard: a name whose join leaves the directory for one beside it is
    # neither the directory nor a directory above it, so it is used as given,
    # and the working directory stays the block's.
    server = build(tmp_path, "quiche", "quiche")["quiche_server"]
    _with_quiche_block(server, "server", lambda block: _set(block, "binary.name", name))
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert command["command_binary"] == command_binary
    assert command["working_dir"] == QUICHE_TREE
    assert warnings == []


@pytest.mark.parametrize(
    ("host", "listen"),
    [
        ("0.0.0.0", "0.0.0.0:4443"),
        ("10.0.0.5", "10.0.0.5:4443"),
        ("::", "[::]:4443"),
        ("fd00::5", "[fd00::5]:4443"),
        ("[::1]", "[::1]:4443"),
        ("::ffff:1.2.3.4", "[::ffff:1.2.3.4]:4443"),
    ],
)
def test_the_quiche_server_listens_on_its_address_and_port(tmp_path, host, listen):
    # quiche-server parses --listen as one socket address, an IP address and a
    # port: an IPv6 address goes in brackets before the port. Each row is a
    # guard: it bounds the refusal of what is not an IP address.
    server = build(tmp_path, "quiche", "quiche")["quiche_server"]
    _with_quiche_block(
        server, "server", lambda block: _set(block, "network.host", host)
    )

    assert quiche_options(server.generate_run_command())["listen"] == listen


@pytest.mark.parametrize(
    ("change", "keys"),
    [
        (lambda block: _drop(block, "binary"), ["binary.dir", "binary.name"]),
        (lambda block: _drop(block, "binary.dir"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", ""), ["binary.dir"]),
        # The binary is the command's, which the entrypoint checks with ldd:
        # the directory must be absolute, so the binary's path is too.
        (lambda block: _set(block, "binary.dir", "opt/quiche"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", "."), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", ["/opt"]), ["binary.dir"]),
        # The binary's path is rendered unquoted and split with shlex, and the
        # entrypoint puts the working directory in a double-quoted cd.
        (lambda block: _set(block, "binary.dir", "/opt/my quiche"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", "/opt/$HOME"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", "/opt/`id`"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", '/opt/"q'), ["binary.dir"]),
        (lambda block: _set(block, "binary.name", 0), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "  "), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "quiche server"), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "quiche'server"), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "a\\b"), ["binary.name"]),
        # A name of "." would make the binary the directory itself; one whose
        # join with the directory is the directory or a directory above it
        # would too, and an absolute name would leave the directory out.
        (lambda block: _set(block, "binary.name", "."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", ".."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "target/.."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "target/../.."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "../../.."), ["binary.name"]),
        (
            lambda block: _set(block, "binary.name", "/usr/bin/quiche-server"),
            ["binary.name"],
        ),
        (
            lambda block: _set(block, "binary.name", "//usr/bin/quiche-server"),
            ["binary.name"],
        ),
        (
            lambda block: _set(block, "binary", "quiche-server"),
            ["binary.dir", "binary.name"],
        ),
        (lambda block: _set(block, "network", {}), ["network.port", "network.host"]),
        (lambda block: _set(block, "network.port", 0), ["network.port"]),
        (lambda block: _set(block, "network.port", "quic"), ["network.port"]),
        (lambda block: _set(block, "network.port", True), ["network.port"]),
        (lambda block: _set(block, "network.port", 65536), ["network.port"]),
        # The address is one word: non-empty text holding no whitespace and
        # none of the characters refused in a path.
        (lambda block: _set(block, "network.host", False), ["network.host"]),
        (lambda block: _set(block, "network.host", " "), ["network.host"]),
        (lambda block: _set(block, "network.host", "0.0.0.0 x"), ["network.host"]),
        (lambda block: _set(block, "network.host", "$HOST"), ["network.host"]),
        # quiche-server parses --listen as one socket address and panics on
        # any other text: a host is an IPv4 address, or an IPv6 address
        # without a zone id, which alone may be in brackets. It resolves no
        # name.
        (lambda block: _set(block, "network.host", "localhost"), ["network.host"]),
        (
            lambda block: _set(block, "network.host", "quiche_server"),
            ["network.host"],
        ),
        (lambda block: _set(block, "network.host", "quiche.test"), ["network.host"]),
        (lambda block: _set(block, "network.host", "999.1.1.1"), ["network.host"]),
        (lambda block: _set(block, "network.host", "1.2.3"), ["network.host"]),
        (lambda block: _set(block, "network.host", "0.0.0.0/8"), ["network.host"]),
        (lambda block: _set(block, "network.host", "-x"), ["network.host"]),
        (lambda block: _set(block, "network.host", "fe80::1%eth0"), ["network.host"]),
        (
            lambda block: _set(block, "network.host", "[fe80::1%eth0]"),
            ["network.host"],
        ),
        (lambda block: _set(block, "network.host", "fe80::1%2"), ["network.host"]),
        (lambda block: _set(block, "network.host", "0.0.0.0:4443"), ["network.host"]),
        (
            lambda block: _set(block, "network.host", "quiche.test:4443"),
            ["network.host"],
        ),
        (lambda block: _set(block, "network.host", "[::1]:4443"), ["network.host"]),
        (lambda block: _set(block, "network.host", "fd00::g"), ["network.host"]),
        (lambda block: _set(block, "network.host", "[0.0.0.0]"), ["network.host"]),
        (lambda block: _set(block, "network.host", "[quiche]"), ["network.host"]),
        (lambda block: _set(block, "network.host", "[::1"), ["network.host"]),
        (lambda block: _set(block, "network.host", "::1]"), ["network.host"]),
    ],
    ids=[
        "no-binary",
        "no-dir",
        "empty-dir",
        "relative-dir",
        "dot-dir",
        "list-dir",
        "spaced-dir",
        "dollar-dir",
        "backquote-dir",
        "quote-dir",
        "zero-name",
        "blank-name",
        "spaced-name",
        "quote-name",
        "backslash-name",
        "dot-name",
        "dot-dot-name",
        "name-ending-in-dot-dot",
        "name-above-the-directory",
        "name-at-the-root",
        "absolute-name",
        "absolute-name-with-two-leading-slashes",
        "text-binary",
        "network-empty",
        "zero-port",
        "word-port",
        "boolean-port",
        "port-above-65535",
        "false-host",
        "blank-host",
        "spaced-host",
        "dollar-host",
        "localhost-host",
        "service-name-host",
        "dotted-name-host",
        "ipv4-host-with-an-octet-above-255",
        "ipv4-host-with-three-octets",
        "network-host",
        "option-like-host",
        "ipv6-host-with-a-named-zone",
        "bracketed-ipv6-host-with-a-named-zone",
        "ipv6-host-with-a-numeric-zone",
        "ipv4-host-with-port",
        "name-host-with-port",
        "bracketed-ipv6-host-with-port",
        "colon-host-not-an-address",
        "bracketed-ipv4-host",
        "bracketed-name-host",
        "unclosed-bracket-host",
        "unopened-bracket-host",
    ],
)
def test_a_partial_quiche_server_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, keys
):
    server = build(tmp_path, "quiche", "quiche")["quiche_server"]
    expected = server.generate_run_command()
    _with_quiche_block(server, "server", change)
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert command == expected
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert "quiche_server" in message


def _without_name_and_network(block):
    """Drop the binary's name and the network from a block."""
    _drop(block, "binary.name")
    _drop(block, "network")


@pytest.mark.parametrize(
    ("change", "keys"),
    [(_without_name_and_network, ["binary.name", "network.port"])],
    ids=["no-name-or-network"],
)
def test_a_partial_quiche_client_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, keys
):
    # The client's defaults are its own: the client binary, not the server's.
    client = build(tmp_path, "quiche", "quiche")["quiche_client"]
    expected = client.generate_run_command()
    _with_quiche_block(client, "client", change)
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert command == expected
    assert command["command_binary"] == QUICHE_CLIENT
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert "quiche_client" in message


# The options each role's rfc9000 additional parameters pass.
QUICHE_ADDITIONAL_OPTIONS = {
    "server": ["no_retry", "no_grease"],
    "client": ["wire_version", "no_verify", "dump_json", "requests"],
}


@pytest.mark.parametrize(
    ("change", "warned"),
    [
        (lambda block: _drop(block, "protocol"), True),
        (lambda block: _set(block, "protocol", None), True),
        (lambda block: _drop(block, "protocol.additional_parameters"), True),
        (lambda block: _set(block, "protocol.additional_parameters", None), True),
        # An empty text is set: the block passes nothing on purpose. A guard:
        # it bounds the warning to a missing or null value.
        (lambda block: _set(block, "protocol.additional_parameters", ""), False),
    ],
    ids=[
        "no-protocol",
        "null-protocol",
        "no-additional-parameters",
        "null-additional-parameters",
        "empty-additional-parameters",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quiche_block_without_additional_parameters_passes_none_with_a_warning(
    tmp_path, warnings_of, role, change, warned
):
    # The block's additional parameters are its own: the rfc9000 ones are not
    # taken, so a client without them asks for version negotiation and checks
    # the server's certificate.
    manager = build(tmp_path, "quiche", "quiche")[f"quiche_{role}"]
    _with_quiche_block(manager, role, change)
    warnings = warnings_of(manager)
    defaults = {"server": QUICHE_SERVER_OPTIONS, "client": QUICHE_CLIENT_OPTIONS}[role]

    command = manager.generate_run_command()

    assert quiche_options(command) == {
        option: value
        for option, value in defaults.items()
        if option not in QUICHE_ADDITIONAL_OPTIONS[role]
    }
    assert len(warnings) == (1 if warned else 0)
    for message in warnings:
        assert f"quiche_{role}" in message
        assert f"{role} block has no protocol.additional_parameters" in message


@pytest.mark.parametrize("value", ["--no-retry '", 10, 0, False, [], {}])
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_quiche_additional_parameters_names_the_service_and_the_value(
    tmp_path, role, value
):
    manager = build(tmp_path, "quiche", "quiche")[f"quiche_{role}"]
    _with_quiche_block(
        manager,
        role,
        lambda block: _set(block, "protocol.additional_parameters", value),
    )

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"quiche_{role}" in message
    assert f"{role} additional_parameters {value!r}" in message


@pytest.mark.parametrize("value", ["--no-retry", ["--no-retry"], 0])
def test_a_quiche_protocol_that_is_not_a_mapping_names_the_service_and_the_value(
    tmp_path, value
):
    server = build(tmp_path, "quiche", "quiche")["quiche_server"]
    _with_quiche_block(server, "server", lambda block: _set(block, "protocol", value))

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "quiche_server" in message
    assert f"server protocol {value!r} is not a mapping" in message


@pytest.mark.parametrize(
    "value",
    [None, {}, [], "--no-retry --no-grease", ["--no-retry"], 0],
    ids=["null", "empty", "empty-list", "text", "list", "zero"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quiche_role_block_that_is_not_a_non_empty_mapping_is_named_in_a_warning(
    tmp_path, warnings_of, role, value
):
    # The block is there but holds no usable piece: the rfc9000 block runs,
    # and the warning names the role and the value found.
    manager = build(tmp_path, "quiche", "quiche")[f"quiche_{role}"]
    expected = manager.generate_run_command()
    implementation = manager.service_config_to_test.implementation
    implementation.version_config = {
        **copy.deepcopy(implementation.version_config),
        role: value,
    }
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command == expected
    assert len(warnings) == 1
    assert f"quiche_{role}" in warnings[0]
    assert f"{role} block ({value!r})" in warnings[0]


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quiche_version_config_without_the_roles_block_is_not_warned(
    tmp_path, warnings_of, role
):
    # A guard: it bounds the warning above to a block that is there.
    manager = build(tmp_path, "quiche", "quiche")[f"quiche_{role}"]
    expected = manager.generate_run_command()
    implementation = manager.service_config_to_test.implementation
    implementation.version_config = {
        name: block
        for name, block in implementation.version_config.items()
        if name != role
    }
    warnings = warnings_of(manager)

    assert manager.generate_run_command() == expected
    assert warnings == []


@pytest.mark.parametrize(
    ("target", "url"),
    [
        ("fd00::5", "https://[fd00::5]:4443/index.html"),
        # Guards: a bracketed address, a name and an IPv4 address are used as
        # they stand.
        ("[fd00::5]", "https://[fd00::5]:4443/index.html"),
        ("quiche_server", "https://quiche_server:4443/index.html"),
        ("srv-1.example", "https://srv-1.example:4443/index.html"),
        ("10.0.0.5", "https://10.0.0.5:4443/index.html"),
    ],
    ids=[
        "ipv6-target",
        "bracketed-ipv6-target",
        "name-target",
        "dotted-name-target",
        "ipv4-target",
    ],
)
def test_the_quiche_client_puts_an_ipv6_target_in_brackets(
    tmp_path, warnings_of, target, url
):
    # The URL's host is followed by its port, so an IPv6 address there goes
    # in brackets, as in the server's --listen.
    client = build(tmp_path, "quiche", "quiche")["quiche_client"]
    client.service_config_to_test.protocol.target = target
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert quiche_options(command) == {**QUICHE_CLIENT_OPTIONS, "url": [url]}
    assert warnings == []


def test_a_quiche_target_holding_a_dollar_sign_is_not_passed(tmp_path, warnings_of):
    # The entrypoint writes the command inside FULL_CMD="...", where a dollar
    # sign would expand, though the command quotes the URL. No host name or
    # address holds one: the default target is requested instead.
    client = build(tmp_path, "quiche", "quiche")["quiche_client"]
    client.service_config_to_test.protocol.target = "srv$HOME"
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert quiche_options(command) == {
        **QUICHE_CLIENT_OPTIONS,
        "url": ["https://localhost:4443/index.html"],
    }
    assert len(warnings) == 1
    assert "quiche_client" in warnings[0]
    assert "configuration's protocol.target 'srv$HOME' " in warnings[0]


@pytest.mark.parametrize(
    "target",
    [
        "fe80::1%eth0",
        "[fe80::1%eth0]",
        "name:4443",
        "[fd00::5",
        "fd00::5]",
        "[10.0.0.5]",
        "srv@evil",
        "a/b",
        "srv x",
        " ",
        "srv\n",
        'srv`id`"x\\y',
    ],
    ids=[
        "ipv6-named-zone",
        "bracketed-ipv6-named-zone",
        "name-with-port",
        "unclosed-bracket",
        "unopened-bracket",
        "bracketed-ipv4",
        "userinfo",
        "slash",
        "inner-space",
        "blank",
        "trailing-newline",
        "backquote-quote-backslash",
    ],
)
def test_a_quiche_target_that_is_not_a_host_or_an_address_is_not_passed(
    tmp_path, warnings_of, target
):
    # The URL holds the target after https://, so any other text would change
    # the host or the path the client requests, or make a URL that names no
    # host. The default target is requested instead.
    client = build(tmp_path, "quiche", "quiche")["quiche_client"]
    client.service_config_to_test.protocol.target = target
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert quiche_options(command) == {
        **QUICHE_CLIENT_OPTIONS,
        "url": ["https://localhost:4443/index.html"],
    }
    assert len(warnings) == 1
    assert "quiche_client" in warnings[0]
    assert (
        f"protocol.target {target!r} is not a host name, an IPv4 address or an "
        "IPv6 address without a zone id; the default 'localhost' applies"
    ) in warnings[0]


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_quiche_command_reaches_the_entrypoint_with_its_built_binary(
    tmp_path, role
):
    # The text the entrypoint runs; what bash -c makes of it in the image is
    # read when the image runs.
    managers = build(tmp_path, "quiche", "quiche")
    manager = managers.pop(f"quiche_{role}")
    command = manager.generate_run_command()
    binary = {"server": QUICHE_SERVER, "client": QUICHE_CLIENT}[role]

    lines = render_entrypoint(tmp_path, manager, list(managers.values())).split("\n")

    ldd = (
        f'ldd {binary} >> "$RUNTIME_DIR/ldd_output.log" '
        '2>> "$RUNTIME_DIR/ldd_error.log"'
    )
    assert lines.count(ldd) == 1
    assert f'FULL_CMD="{binary} {command["command_args"]}"' in lines


QUICHE_SHIPPED_CONFIG = (
    Path(panther.__file__).resolve().parents[1]
    / "experiment-config"
    / "protocols"
    / "quic"
    / "experiment_config_quic_quiche.yaml"
)


def test_the_shipped_quiche_server_reaches_the_entrypoint_beside_its_ivy_client(
    tmp_path, monkeypatch
):
    """The shipped quiche config's pair: a quiche server, the Ivy QUIC client.

    The config is the shipped one, with its output paths moved under the
    test's directory. The Ivy tester is the panther_ivy submodule's plugin:
    without it the test is skipped. The server's entrypoint is rendered with
    the Ivy client as its peer, and the client's own command targets the
    server on the port the server listens on and publishes. A guard: it
    passes on any manager code that renders this command.
    """
    pytest.importorskip("panther.plugins.services.testers.panther_ivy.panther_ivy")
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")
    config = yaml.safe_load(QUICHE_SHIPPED_CONFIG.read_text())
    config["paths"]["output_dir"] = str(tmp_path / "outputs")
    config["paths"]["log_dir"] = str(tmp_path / "outputs" / "logs")
    path = tmp_path / "quiche.yaml"
    path.write_text(yaml.safe_dump(config))
    managers = managers_of(tmp_path, path)
    server = managers.pop("quiche_server")
    [client] = managers.values()
    command = server.generate_run_command()
    port = quiche_options(command)["listen"].rsplit(":", 1)[1]
    # The Ivy client's command passes its settings as name=value words.
    client_settings = dict(
        word.split("=", 1)
        for word in shlex.split(client.generate_run_command()["command_args"])
    )

    lines = render_entrypoint(tmp_path, server, [client]).split("\n")

    assert client.service_name == "ivy_client"
    assert client.service_config_to_test.protocol.target == "quiche_server"
    assert client_settings["server_port"] == port
    assert server.service_config_to_test.ports == [f"{port}:{port}/udp"]
    ldd = (
        f'ldd {QUICHE_SERVER} >> "$RUNTIME_DIR/ldd_output.log" '
        '2>> "$RUNTIME_DIR/ldd_error.log"'
    )
    assert lines.count(ldd) == 1
    assert (
        f'FULL_CMD="{QUICHE_SERVER} --listen 0.0.0.0:4443 --cert /opt/certs/cert.pem '
        "--key /opt/certs/key.pem --root /var/www --early-data --no-retry "
        '--no-grease"'
    ) in lines


def test_the_quiche_version_config_runs_the_built_binaries():
    config = yaml.safe_load((QUICHE / "version_configs" / "rfc9000.yaml").read_text())

    assert config["commit"] == QUICHE_COMMIT
    for role, binary in (("server", QUICHE_SERVER), ("client", QUICHE_CLIENT)):
        block = config[role]
        path = posixpath.join(block["binary"]["dir"], block["binary"]["name"])
        assert posixpath.normpath(path) == binary, role
    assert "cargo" not in json.dumps(config)


def quiche_build_stage(name):
    """Return a quiche build file's instructions up to its first cargo build."""
    steps = instructions(QUICHE / name)
    return steps[: first_run(steps, "cargo build") + 1]


@pytest.mark.parametrize("name", QUICHE_DOCKERFILES)
def test_the_quiche_build_file_text_builds_the_binaries_the_commands_run(
    tmp_path, name
):
    managers = build(tmp_path, "quiche", "quiche")
    stage = quiche_build_stage(name)
    [workdir] = [step for step in stage if step.startswith("WORKDIR ")][-1:]
    checkout = first_run(stage, f"git checkout {QUICHE_COMMIT}")
    [build_words] = [
        words for words in run_commands(stage[-1:]) if words[:2] == ["cargo", "build"]
    ]

    assert workdir == f"WORKDIR {QUICHE_TREE}"
    assert checkout < len(stage) - 1
    assert build_words == [
        "cargo",
        "build",
        "--locked",
        "--bin",
        "quiche-server",
        "--bin",
        "quiche-client",
    ]
    built = {
        posixpath.join(QUICHE_TREE, "target", "debug", program)
        for program in build_words[4::2]
    }
    assert {
        manager.generate_run_command()["command_binary"]
        for manager in managers.values()
    } == built


@pytest.mark.parametrize("name", QUICHE_DOCKERFILES)
def test_the_quiche_build_file_text_masks_no_failed_build_step(name):
    # A failed build fails the image; only the test run's failure is ignored.
    steps = instructions(QUICHE / name)
    build_step = steps[first_run(steps, "cargo build")]
    [build_command] = [
        command
        for command in build_step[len("RUN ") :].split("&&")
        if "cargo build" in command
    ]

    assert "||" not in build_command
    assert ";" not in build_command
    assert "cargo test || true" in " ".join(steps)


def build_commands(steps):
    """Return a build file's shell commands in order, each with its directory.

    Each RUN's script (its ``--`` flags dropped) is split into commands at
    ``&&``, ``||``, ``;``, ``|``, ``&`` and parentheses, and each command into
    words with shlex. A command's directory is the last WORKDIR's (a stage
    built from an earlier stage starts in that stage's), changed by each
    ``cd`` before it in the same RUN, a ``cd`` inside parentheses included.
    It is None when no WORKDIR has set it, or when a WORKDIR or a ``cd``
    names a directory this cannot read (one held in a variable, or ``cd``
    with no directory or ``-``).
    """
    found = []
    stage_directories = {}
    stage = None
    directory = None
    for step in steps:
        keyword, _, rest = step.partition(" ")
        keyword = keyword.upper()
        if keyword == "FROM":
            words = [word for word in rest.split() if not word.startswith("--")]
            directory = stage_directories.get(words[0])
            stage = words[2] if len(words) == 3 and words[1].upper() == "AS" else None
        elif keyword == "WORKDIR":
            directory = path_of(directory, rest.strip())
        elif keyword == "RUN":
            script = rest
            while script.startswith("--"):
                script = script.split(None, 1)[1]
            lexer = shlex.shlex(script, posix=True, punctuation_chars=";&|()")
            lexer.whitespace_split = True
            here, words = directory, []
            for token in [*lexer, ";"]:
                if token and all(char in ";&|()" for char in token):
                    if words:
                        found.append((here, words))
                        if words[0] == "cd":
                            here = path_of(here, words[1]) if len(words) == 2 else None
                    words = []
                else:
                    words.append(token)
        if stage is not None:
            stage_directories[stage] = directory
    return found


def path_of(directory, word):
    """Return the normalised absolute path a word names in a directory.

    None when the path cannot be read: the word holds a variable or a command
    substitution, or it is relative (or ``-``) and the directory is None.
    """
    if "$" in word or "`" in word or word == "-":
        return None
    if not word.startswith("/"):
        if directory is None:
            return None
        word = posixpath.join(directory, word)
    # normpath keeps exactly two leading slashes; Linux reads them as one.
    return "/" + posixpath.normpath(word).lstrip("/")


# The commands that remove or move each path they are given.
REMOVING_PROGRAMS = ("rm", "rmdir", "unlink", "mv")


def removed_words(words):
    """Return the words naming what a command removes or moves, else [].

    For rm, rmdir, unlink and mv: each operand, every word after the program
    that is not an option (``--`` ends the options). For find with
    ``-delete``, or with ``-exec`` or ``-execdir`` running one of those
    programs: each starting point, the words before its expression.
    """
    if words[0] in REMOVING_PROGRAMS:
        operands, options = [], True
        for word in words[1:]:
            if options and word == "--":
                options = False
            elif not (options and word.startswith("-")):
                operands.append(word)
        return operands
    if words[0] == "find" and (
        "-delete" in words
        or any(
            word in ("-exec", "-execdir") and following in REMOVING_PROGRAMS
            for word, following in zip(words, words[1:])
        )
    ):
        starts = []
        for word in words[1:]:
            if word.startswith("-") or word in ("!", "("):
                break
            starts.append(word)
        return starts
    return []


def takes_away(directory, word, held):
    """Return whether a removed or moved word may name one of the held paths.

    The word is read as a path in the command's directory and normalised; a
    glob in it matches each held path component by component. A word that
    holds a variable or a command substitution may name anything. A relative
    word in a directory this cannot read names a held path whose last
    components it matches, a glob only when the word holds a ``/``; one that
    is ``.`` or starts with ``..`` may name anything.
    """
    if "$" in word or "`" in word:
        return True
    path = path_of(directory, word)
    if path is not None:
        return any(
            held_path == path or PurePosixPath(held_path).match(path)
            for held_path in held
        )
    pattern = posixpath.normpath(word)
    if pattern == "." or pattern.split("/")[0] == "..":
        return True
    if "/" not in word and any(char in word for char in "*?["):
        return False
    return any(PurePosixPath(held_path).match(pattern) for held_path in held)


@pytest.mark.parametrize("name", QUICHE_DOCKERFILES)
def test_the_quiche_build_file_text_writes_the_object_the_client_requests(
    tmp_path, name
):
    # The Ivy QUIC tester requests GET /index.html, the path quiche's client
    # requests; without the file quiche's server answers 404.
    managers = build(tmp_path, "quiche", "quiche")
    root = quiche_options(managers["quiche_server"].generate_run_command())["root"]
    [url] = quiche_options(managers["quiche_client"].generate_run_command())["url"]
    commands = build_commands(instructions(QUICHE / name))
    target = root + urlparse(url).path

    [write] = [
        index
        for index, (_, words) in enumerate(commands)
        if len(words) >= 3 and words[-2:] == [">", target]
    ]
    made_before = [
        path_of(directory, word)
        for directory, words in commands[:write]
        if words[:2] == ["mkdir", "-p"]
        for word in words[2:]
    ]
    # The file and every directory above it, each of which a later rm, rmdir,
    # unlink, mv or find -delete could take away.
    held = [target, *(str(parent) for parent in PurePosixPath(target).parents)]
    taken_after = [
        words
        for directory, words in commands[write + 1 :]
        if any(takes_away(directory, word, held) for word in removed_words(words))
    ]

    assert root == QUICHE_ROOT
    assert urlparse(url).path == "/index.html"
    # The file is written into a directory the image has already made.
    assert root in made_before
    # No later step removes or moves the file, or a directory above it.
    assert taken_after == []


# --- quinn ---------------------------------------------------------------------

QUINN = QUIC_IUTS / "quinn"
QUINN_DOCKERFILES = ["Dockerfile", "Dockerfile.buildkit"]
QUINN_TREE = "/opt/quinn"
# server and client are examples of quinn's quinn package (quinn/examples/),
# which cargo build --examples writes to the workspace root's
# target/debug/examples/ in its default dev profile.
QUINN_SERVER = "/opt/quinn/target/debug/examples/server"
QUINN_CLIENT = "/opt/quinn/target/debug/examples/client"
# The directory the server serves, which the image makes and writes the
# object the client requests into.
QUINN_ROOT = "/var/www"
QUINN_COMMIT = "bb02a12a8435a7732a1d762783eeacbb7e50418e"
# PANTHER's copy of the pinned example client, which both build files lay
# over the clone's example client before the build.
QUINN_CLIENT_SOURCE = QUINN / "file_to_change" / "bb02a12a" / "client.rs"
QUINN_CLIENT_EXAMPLE = "/opt/quinn/quinn/examples/client.rs"
# The options each command passes, as its program parses them (the options
# left at their default are left out).
QUINN_SERVER_OPTIONS = {
    "root": QUINN_ROOT,
    "listen": "0.0.0.0:4443",
    "cert": "/opt/certs/cert.pem",
    "key": "/opt/certs/key.pem",
}
QUINN_CLIENT_OPTIONS = {
    "url": "https://quinn_server:4443/index.html",
    "insecure": True,
}

# The options of the example server and client at the pinned commit, as
# (flags, takes a value): quinn/examples/server.rs:22-48 and
# quinn/examples/client.rs:23-48 (clap's derive), with the --insecure flag of
# PANTHER's client copy. Each program takes one positional argument: the
# server the directory it serves, the client the URL it requests. clap makes
# either program exit on any other option, on an option missing its value, on
# a second positional argument and on an abbreviated option.
QUINN_PROGRAM_OPTIONS = {
    "server": [
        (("--keylog",), False),
        (("-k", "--key"), True),
        (("-c", "--cert"), True),
        (("--stateless-retry",), False),
        (("--listen",), True),
        (("--block",), True),
        (("--connection-limit",), True),
    ],
    "client": [
        (("--keylog",), False),
        (("--host",), True),
        (("--ca",), True),
        (("--rebind",), False),
        (("--bind",), True),
        (("--insecure",), False),
    ],
}
QUINN_POSITIONAL = {"server": "root", "client": "url"}


def quinn_parser(program):
    """Return a parser with the options of a pinned quinn example program."""
    parser = argparse.ArgumentParser(prog=program, add_help=False, allow_abbrev=False)
    parser.add_argument(QUINN_POSITIONAL[program])
    for flags, takes_value in QUINN_PROGRAM_OPTIONS[program]:
        if takes_value:
            parser.add_argument(*flags)
        else:
            parser.add_argument(*flags, action="store_true")
    return parser


def quinn_options(command):
    """Return the options a quinn run command's program reads.

    The program is the command's binary; the options are those its parser
    reads, without the ones left at their default. An option the program does
    not know, or a second positional argument, fails the assertion; an option
    missing its value, or a missing positional argument, fails the parse.
    """
    program = posixpath.basename(command["command_binary"])
    parsed, unknown = quinn_parser(program).parse_known_args(
        shlex.split(command["command_args"])
    )
    assert unknown == [], unknown
    return {
        name: value
        for name, value in vars(parsed).items()
        if value not in (None, False)
    }


def _with_quinn_block(manager, role, change):
    """Apply ``change`` to a copy of a quinn manager's version config block."""
    implementation = manager.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    change(version_config[role])
    implementation.version_config = version_config


def test_the_quinn_server_runs_its_built_server_binary(tmp_path):
    server = build(tmp_path, "quinn", "quinn")["quinn_server"]

    command = server.generate_run_command()

    assert command["command_binary"] == QUINN_SERVER
    assert command["working_dir"] == QUINN_TREE
    assert command["environment"] == {}
    assert quinn_options(command) == QUINN_SERVER_OPTIONS
    assert server.initialize_commands()["run_cmd"] == command


def test_the_quinn_client_requests_the_server(tmp_path):
    client = build(tmp_path, "quinn", "quinn")["quinn_client"]

    command = client.generate_run_command()

    assert command["command_binary"] == QUINN_CLIENT
    assert command["working_dir"] == QUINN_TREE
    assert command["environment"] == {}
    assert quinn_options(command) == QUINN_CLIENT_OPTIONS
    assert client.initialize_commands()["run_cmd"] == command


def test_a_quinn_peer_runs_the_client_binary(tmp_path):
    client = build(tmp_path, "quinn", "quinn")["quinn_client"]
    client.service_config_to_test.protocol.role = ProtocolRole.PEER

    command = client.generate_run_command()

    assert command["command_binary"] == QUINN_CLIENT
    assert quinn_options(command) == QUINN_CLIENT_OPTIONS


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_quinn_service_keeps_its_rust_environment(tmp_path, role):
    # RUST_LOG, which the examples' log filter reads, and RUST_BACKTRACE reach
    # the container through the manager's environments, not through the run
    # command's.
    manager = build(tmp_path, "quinn", "quinn")[f"quinn_{role}"]

    assert manager.environments["RUST_LOG"] == "info"
    assert manager.environments["RUST_BACKTRACE"] == "1"
    assert manager.environments["ROLE"] == role


# The configuration fields quinn's run command does not read: the client
# connects to the service's protocol.target on the version config's port and
# requests the object the image writes, and the pinned examples have no option
# for the others.
QUINN_UNREAD_FIELDS = [
    ("max_concurrent_streams", "100"),
    ("host", "quinn.test"),
    ("port", "5443"),
    ("path", "/srv/other.html"),
    ("requests", "3"),
    ("concurrent", "2"),
    ("interval", "5"),
]


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quinn_field_the_command_does_not_read_is_named_in_a_warning(
    tmp_path, warnings_of, role
):
    fields = dict(QUINN_UNREAD_FIELDS)
    managers = build(
        tmp_path, "quinn", "quinn", server_fields=fields, client_fields=fields
    )
    manager = managers[f"quinn_{role}"]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (
        quinn_options(command)
        == {
            "server": QUINN_SERVER_OPTIONS,
            "client": QUINN_CLIENT_OPTIONS,
        }[role]
    )
    assert len(warnings) == len(QUINN_UNREAD_FIELDS)
    for (field, _), message in zip(QUINN_UNREAD_FIELDS, warnings):
        assert f"quinn_{role}" in message
        assert f"configuration's {field} " in message


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_null_quinn_field_the_command_does_not_read_is_not_warned(
    tmp_path, warnings_of, role
):
    # Every unread field but the last is null, and the last is set: its
    # warning shows the fields are read, and it is the only one.
    *nulls, (set_field, set_value) = QUINN_UNREAD_FIELDS
    fields = {field: "null" for field, _ in nulls}
    fields[set_field] = set_value
    managers = build(
        tmp_path, "quinn", "quinn", server_fields=fields, client_fields=fields
    )
    manager = managers[f"quinn_{role}"]
    warnings = warnings_of(manager)

    manager.generate_run_command()

    assert len(warnings) == 1
    assert f"configuration's {set_field} " in warnings[0]


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_rfc9000_quinn_blocks_render_without_a_warning(tmp_path, warnings_of, role):
    manager = build(tmp_path, "quinn", "quinn")[f"quinn_{role}"]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (
        command["command_binary"]
        == {
            "server": QUINN_SERVER,
            "client": QUINN_CLIENT,
        }[role]
    )
    assert warnings == []


def test_without_a_version_quinn_uses_the_rfc9000_defaults(tmp_path, warnings_of):
    # Without protocol.version the version config is rfc9000's; without that
    # one, the plugin's own defaults render the same command.
    managers = build(tmp_path, "quinn", "quinn", version=None)
    rfc9000 = yaml.safe_load((QUINN / "version_configs" / "rfc9000.yaml").read_text())
    for name, binary, expected in (
        ("quinn_server", QUINN_SERVER, QUINN_SERVER_OPTIONS),
        ("quinn_client", QUINN_CLIENT, QUINN_CLIENT_OPTIONS),
    ):
        manager = managers[name]
        implementation = manager.service_config_to_test.implementation
        assert implementation.version_config == rfc9000
        implementation.version_config = {}
        warnings = warnings_of(manager)

        command = manager.generate_run_command()

        assert command["command_binary"] == binary, name
        assert quinn_options(command) == expected, name
        assert warnings == []
        # The same command as the rfc9000 version config's.
        implementation.version_config = rfc9000
        assert manager.generate_run_command() == command, name


def test_a_quinn_server_block_is_used_as_it_stands(tmp_path):
    server = build(tmp_path, "quinn", "quinn")["quinn_server"]
    _with_quinn_block(
        server,
        "server",
        lambda block: block.update(
            {
                "protocol": {"additional_parameters": "--stateless-retry"},
                "binary": {"dir": "/srv/quinn/", "name": "bin/../server"},
                "network": {"host": "10.0.0.5", "port": 5443},
            }
        ),
    )

    command = server.generate_run_command()

    assert command["command_binary"] == "/srv/quinn/server"
    assert command["working_dir"] == "/srv/quinn"
    assert quinn_options(command) == {
        "root": QUINN_ROOT,
        "listen": "10.0.0.5:5443",
        "cert": "/opt/certs/cert.pem",
        "key": "/opt/certs/key.pem",
        "stateless_retry": True,
    }


def test_a_quinn_client_block_is_used_as_it_stands(tmp_path):
    client = build(tmp_path, "quinn", "quinn")["quinn_client"]
    _with_quinn_block(
        client,
        "client",
        lambda block: block.update(
            {
                "protocol": {"additional_parameters": "--insecure --bind 0.0.0.0:0"},
                "binary": {"dir": "/srv/quinn", "name": "client"},
                "network": {"port": 5443},
            }
        ),
    )

    command = client.generate_run_command()

    assert command["command_binary"] == "/srv/quinn/client"
    assert quinn_options(command) == {
        "url": "https://quinn_server:5443/index.html",
        "insecure": True,
        "bind": "0.0.0.0:0",
    }


@pytest.mark.parametrize(
    ("directory", "working_dir"),
    [
        ("/srv/quinn/", "/srv/quinn"),
        ("/srv//quinn/./", "/srv/quinn"),
        ("/srv/x/../quinn", "/srv/quinn"),
        # POSIX path rules keep exactly two leading slashes; Linux reads them
        # as one.
        ("//srv/quinn", "/srv/quinn"),
        ("///srv/quinn", "/srv/quinn"),
    ],
)
def test_the_quinn_working_directory_is_normalised(tmp_path, directory, working_dir):
    server = build(tmp_path, "quinn", "quinn")["quinn_server"]
    _with_quinn_block(
        server, "server", lambda block: _set(block, "binary.dir", directory)
    )

    command = server.generate_run_command()

    assert command["working_dir"] == working_dir
    assert command["command_binary"] == working_dir + "/target/debug/examples/server"


@pytest.mark.parametrize(
    ("host", "listen"),
    [
        ("::", "[::]:4443"),
        ("fd00::5", "[fd00::5]:4443"),
        ("[::1]", "[::1]:4443"),
        ("10.0.0.5", "10.0.0.5:4443"),
    ],
)
def test_the_quinn_server_listens_on_its_address_and_port(tmp_path, host, listen):
    # quinn's example server parses --listen as one socket address: an IPv6
    # address goes in brackets before the port. Each row is a guard: it
    # bounds the refusal of what is not an IP address without a zone id.
    server = build(tmp_path, "quinn", "quinn")["quinn_server"]
    _with_quinn_block(server, "server", lambda block: _set(block, "network.host", host))

    assert quinn_options(server.generate_run_command())["listen"] == listen


@pytest.mark.parametrize(
    ("change", "keys"),
    [
        (lambda block: _drop(block, "binary"), ["binary.dir", "binary.name"]),
        (lambda block: _drop(block, "binary.dir"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", ""), ["binary.dir"]),
        # The binary is the command's, which the entrypoint checks with ldd:
        # the directory must be absolute, so the binary's path is too.
        (lambda block: _set(block, "binary.dir", "opt/quinn"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", "."), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", ["/opt"]), ["binary.dir"]),
        # The binary's path is rendered unquoted and split with shlex, and the
        # entrypoint puts the working directory in a double-quoted cd.
        (lambda block: _set(block, "binary.dir", "/opt/my quinn"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", "/opt/$HOME"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", "/opt/`id`"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", '/opt/"q'), ["binary.dir"]),
        (lambda block: _set(block, "binary.name", 0), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "  "), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "quinn server"), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "quinn'server"), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "a\\b"), ["binary.name"]),
        # A name of "." would make the binary the directory itself; one whose
        # join with the directory is the directory or a directory above it
        # would too, and an absolute name would leave the directory out.
        (lambda block: _set(block, "binary.name", "."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", ".."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "target/.."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "target/../.."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "../../.."), ["binary.name"]),
        (
            lambda block: _set(block, "binary.name", "/usr/bin/server"),
            ["binary.name"],
        ),
        (
            lambda block: _set(block, "binary.name", "//usr/bin/server"),
            ["binary.name"],
        ),
        (
            lambda block: _set(block, "binary", "server"),
            ["binary.dir", "binary.name"],
        ),
        (lambda block: _set(block, "network", {}), ["network.port", "network.host"]),
        (lambda block: _set(block, "network.port", 0), ["network.port"]),
        (lambda block: _set(block, "network.port", "quic"), ["network.port"]),
        (lambda block: _set(block, "network.port", True), ["network.port"]),
        (lambda block: _set(block, "network.port", 65536), ["network.port"]),
        # The address is one word: non-empty text holding no whitespace and
        # none of the characters refused in a path.
        (lambda block: _set(block, "network.host", False), ["network.host"]),
        (lambda block: _set(block, "network.host", " "), ["network.host"]),
        (lambda block: _set(block, "network.host", "0.0.0.0 x"), ["network.host"]),
        (lambda block: _set(block, "network.host", "$HOST"), ["network.host"]),
        # quinn's example server parses --listen as one socket address, an IP
        # address and a port, and binds no name: a host is an IPv4 address,
        # or an IPv6 address without a zone id, which alone may be in
        # brackets. The server refuses a named zone id at start; a numeric
        # one is refused here too.
        (lambda block: _set(block, "network.host", "quinn.test"), ["network.host"]),
        (lambda block: _set(block, "network.host", "quinn_server"), ["network.host"]),
        (lambda block: _set(block, "network.host", "localhost"), ["network.host"]),
        (lambda block: _set(block, "network.host", "fe80::1%eth0"), ["network.host"]),
        (
            lambda block: _set(block, "network.host", "[fe80::1%eth0]"),
            ["network.host"],
        ),
        (lambda block: _set(block, "network.host", "fe80::1%2"), ["network.host"]),
        (lambda block: _set(block, "network.host", "0.0.0.0:4443"), ["network.host"]),
        (
            lambda block: _set(block, "network.host", "quinn.test:4443"),
            ["network.host"],
        ),
        (lambda block: _set(block, "network.host", "[::1]:4443"), ["network.host"]),
        (lambda block: _set(block, "network.host", "fd00::g"), ["network.host"]),
        (lambda block: _set(block, "network.host", "[0.0.0.0]"), ["network.host"]),
        (lambda block: _set(block, "network.host", "[quinn]"), ["network.host"]),
        (lambda block: _set(block, "network.host", "[::1"), ["network.host"]),
        (lambda block: _set(block, "network.host", "::1]"), ["network.host"]),
    ],
    ids=[
        "no-binary",
        "no-dir",
        "empty-dir",
        "relative-dir",
        "dot-dir",
        "list-dir",
        "spaced-dir",
        "dollar-dir",
        "backquote-dir",
        "quote-dir",
        "zero-name",
        "blank-name",
        "spaced-name",
        "quote-name",
        "backslash-name",
        "dot-name",
        "dot-dot-name",
        "name-ending-in-dot-dot",
        "name-above-the-directory",
        "name-at-the-root",
        "absolute-name",
        "absolute-name-with-two-leading-slashes",
        "text-binary",
        "network-empty",
        "zero-port",
        "word-port",
        "boolean-port",
        "port-above-65535",
        "false-host",
        "blank-host",
        "spaced-host",
        "dollar-host",
        "name-host",
        "service-name-host",
        "localhost-host",
        "ipv6-host-with-a-named-zone",
        "bracketed-ipv6-host-with-a-named-zone",
        "ipv6-host-with-a-numeric-zone",
        "ipv4-host-with-port",
        "name-host-with-port",
        "bracketed-ipv6-host-with-port",
        "colon-host-not-an-address",
        "bracketed-ipv4-host",
        "bracketed-name-host",
        "unclosed-bracket-host",
        "unopened-bracket-host",
    ],
)
def test_a_partial_quinn_server_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, keys
):
    server = build(tmp_path, "quinn", "quinn")["quinn_server"]
    expected = server.generate_run_command()
    _with_quinn_block(server, "server", change)
    warnings = warnings_of(server)

    command = server.generate_run_command()

    assert command == expected
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert "quinn_server" in message


@pytest.mark.parametrize(
    ("change", "keys"),
    [(_without_name_and_network, ["binary.name", "network.port"])],
    ids=["no-name-or-network"],
)
def test_a_partial_quinn_client_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, change, keys
):
    # The client's defaults are its own: the client binary, not the server's.
    client = build(tmp_path, "quinn", "quinn")["quinn_client"]
    expected = client.generate_run_command()
    _with_quinn_block(client, "client", change)
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert command == expected
    assert command["command_binary"] == QUINN_CLIENT
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert "quinn_client" in message


# The options each role's rfc9000 additional parameters pass.
QUINN_ADDITIONAL_OPTIONS = {"server": [], "client": ["insecure"]}


@pytest.mark.parametrize(
    ("change", "warned"),
    [
        (lambda block: _drop(block, "protocol"), True),
        (lambda block: _set(block, "protocol", None), True),
        (lambda block: _drop(block, "protocol.additional_parameters"), True),
        (lambda block: _set(block, "protocol.additional_parameters", None), True),
        # An empty text is set: the block passes nothing on purpose.
        (lambda block: _set(block, "protocol.additional_parameters", ""), False),
    ],
    ids=[
        "no-protocol",
        "null-protocol",
        "no-additional-parameters",
        "null-additional-parameters",
        "empty-additional-parameters",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quinn_block_without_additional_parameters_passes_none_with_a_warning(
    tmp_path, warnings_of, role, change, warned
):
    # The block's additional parameters are its own: the rfc9000 ones are not
    # taken, so a client without them checks the server's certificate.
    manager = build(tmp_path, "quinn", "quinn")[f"quinn_{role}"]
    _with_quinn_block(manager, role, change)
    warnings = warnings_of(manager)
    defaults = {"server": QUINN_SERVER_OPTIONS, "client": QUINN_CLIENT_OPTIONS}[role]

    command = manager.generate_run_command()

    assert quinn_options(command) == {
        option: value
        for option, value in defaults.items()
        if option not in QUINN_ADDITIONAL_OPTIONS[role]
    }
    assert len(warnings) == (1 if warned else 0)
    for message in warnings:
        assert f"quinn_{role}" in message
        assert f"{role} block has no protocol.additional_parameters" in message


@pytest.mark.parametrize("value", ["--insecure '", 10, 0, False, [], {}])
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_quinn_additional_parameters_names_the_service_and_the_value(
    tmp_path, role, value
):
    manager = build(tmp_path, "quinn", "quinn")[f"quinn_{role}"]
    _with_quinn_block(
        manager,
        role,
        lambda block: _set(block, "protocol.additional_parameters", value),
    )

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"quinn_{role}" in message
    assert f"{role} additional_parameters {value!r}" in message


@pytest.mark.parametrize("value", ["--insecure", ["--insecure"], 0])
def test_a_quinn_protocol_that_is_not_a_mapping_names_the_service_and_the_value(
    tmp_path, value
):
    server = build(tmp_path, "quinn", "quinn")["quinn_server"]
    _with_quinn_block(server, "server", lambda block: _set(block, "protocol", value))

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "quinn_server" in message
    assert f"server protocol {value!r} is not a mapping" in message


@pytest.mark.parametrize(
    "value",
    [None, {}, "--insecure --keylog", ["--insecure"], 0],
    ids=["null", "empty", "text", "list", "zero"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quinn_role_block_that_is_not_a_non_empty_mapping_is_named_in_a_warning(
    tmp_path, warnings_of, role, value
):
    # The block is there but holds no usable piece: the rfc9000 block runs,
    # and the warning names the role and the value found.
    manager = build(tmp_path, "quinn", "quinn")[f"quinn_{role}"]
    expected = manager.generate_run_command()
    implementation = manager.service_config_to_test.implementation
    implementation.version_config = {
        **copy.deepcopy(implementation.version_config),
        role: value,
    }
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command == expected
    assert len(warnings) == 1
    assert f"quinn_{role}" in warnings[0]
    assert f"{role} block ({value!r})" in warnings[0]


@pytest.mark.parametrize(
    ("target", "url"),
    [
        ("fd00::5", "https://[fd00::5]:4443/index.html"),
        # Guards: a bracketed address, a name and an IPv4 address are used as
        # they stand.
        ("[fd00::5]", "https://[fd00::5]:4443/index.html"),
        ("quinn_server", "https://quinn_server:4443/index.html"),
        ("srv-1.example", "https://srv-1.example:4443/index.html"),
        ("10.0.0.5", "https://10.0.0.5:4443/index.html"),
    ],
    ids=[
        "ipv6-target",
        "bracketed-ipv6-target",
        "name-target",
        "dotted-name-target",
        "ipv4-target",
    ],
)
def test_the_quinn_client_puts_an_ipv6_target_in_brackets(
    tmp_path, warnings_of, target, url
):
    # The URL's host is followed by its port, so an IPv6 address there goes
    # in brackets, as in the server's --listen.
    client = build(tmp_path, "quinn", "quinn")["quinn_client"]
    client.service_config_to_test.protocol.target = target
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert quinn_options(command) == {**QUINN_CLIENT_OPTIONS, "url": url}
    assert warnings == []


def test_a_quinn_target_holding_a_dollar_sign_is_not_passed(tmp_path, warnings_of):
    # The entrypoint writes the command inside FULL_CMD="...", where a dollar
    # sign would expand, though the command quotes the URL. No host name or
    # address holds one: the default target is requested instead.
    client = build(tmp_path, "quinn", "quinn")["quinn_client"]
    client.service_config_to_test.protocol.target = "srv$HOME"
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert quinn_options(command) == {
        **QUINN_CLIENT_OPTIONS,
        "url": "https://localhost:4443/index.html",
    }
    assert len(warnings) == 1
    assert "quinn_client" in warnings[0]
    assert "configuration's protocol.target 'srv$HOME' " in warnings[0]


@pytest.mark.parametrize(
    "target",
    [
        "fe80::1%eth0",
        "[fe80::1%eth0]",
        "fe80::1%2",
        "name:4443",
        "[fd00::5",
        "fd00::5]",
        "[10.0.0.5]",
        "srv@evil",
        "a/b",
        "srv?x",
        "srv#x",
        "srv x",
        " ",
        "srv\n",
        'srv`id`"x\\y',
    ],
    ids=[
        "ipv6-named-zone",
        "bracketed-ipv6-named-zone",
        "ipv6-numeric-zone",
        "name-with-port",
        "unclosed-bracket",
        "unopened-bracket",
        "bracketed-ipv4",
        "userinfo",
        "slash",
        "question-mark",
        "hash",
        "inner-space",
        "blank",
        "trailing-newline",
        "backquote-quote-backslash",
    ],
)
def test_a_quinn_target_that_is_not_a_host_or_an_address_is_not_passed(
    tmp_path, warnings_of, target
):
    # The URL holds the target after https://, so any other text would change
    # the host or the path the client requests, or make a URL the client's url
    # crate refuses: it reads a bracketed host as an IPv6 address and takes no
    # zone id in it. The default target is requested instead.
    client = build(tmp_path, "quinn", "quinn")["quinn_client"]
    client.service_config_to_test.protocol.target = target
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert quinn_options(command) == {
        **QUINN_CLIENT_OPTIONS,
        "url": "https://localhost:4443/index.html",
    }
    assert len(warnings) == 1
    assert "quinn_client" in warnings[0]
    assert (
        f"protocol.target {target!r} is not a host name, an IPv4 address or an "
        "IPv6 address without a zone id; the default 'localhost' applies"
    ) in warnings[0]


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_quinn_parameters_holding_a_backquote_reach_the_program_as_written(
    tmp_path, warnings_of
):
    # A guard. The additional parameters are passed as written. The entrypoint
    # escapes a backslash, a double quote and a backquote before it writes the
    # command inside FULL_CMD="...", so there none of them expands: bash reads
    # the line back as the command's text. The backquoted word is a command
    # that does nothing, since a backquote left unescaped would run it.
    value = 'srv`true`"x\\y'
    managers = build(tmp_path, "quinn", "quinn")
    client = managers.pop("quinn_client")
    _with_quinn_block(
        client,
        "client",
        lambda block: block["protocol"].update(
            additional_parameters=f"--insecure --host {shlex.quote(value)}"
        ),
    )
    warnings = warnings_of(client)
    command = client.initialize_commands()["run_cmd"]
    [line] = [
        line
        for line in render_entrypoint(tmp_path, client, list(managers.values())).split(
            "\n"
        )
        if line.startswith(f'FULL_CMD="{QUINN_CLIENT} ')
    ]

    read_back = subprocess.run(
        ["bash", "-c", f'{line}\nprintf %s "$FULL_CMD"'],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout

    assert warnings == []
    assert quinn_options(command)["host"] == value
    assert read_back == f"{QUINN_CLIENT} {command['command_args']}"
    assert shlex.split(read_back)[1:] == shlex.split(command["command_args"])


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_quinn_command_reaches_the_entrypoint_with_its_built_binary(tmp_path, role):
    # The text the entrypoint runs; what bash -c makes of it in the image is
    # read when the image runs.
    managers = build(tmp_path, "quinn", "quinn")
    manager = managers.pop(f"quinn_{role}")
    command = manager.generate_run_command()
    binary = {"server": QUINN_SERVER, "client": QUINN_CLIENT}[role]

    lines = render_entrypoint(tmp_path, manager, list(managers.values())).split("\n")

    ldd = (
        f'ldd {binary} >> "$RUNTIME_DIR/ldd_output.log" '
        '2>> "$RUNTIME_DIR/ldd_error.log"'
    )
    assert lines.count(ldd) == 1
    assert f'FULL_CMD="{binary} {command["command_args"]}"' in lines


QUIC_MODERN_CONFIG = (
    Path(panther.__file__).resolve().parents[1]
    / "experiment-config"
    / "protocols"
    / "quic"
    / "experiment_config_quic_modern.yaml"
)


def test_the_shipped_quinn_client_reaches_the_entrypoint_beside_its_picoquic_server(
    tmp_path, monkeypatch
):
    """The shipped modern QUIC config's first test: a picoquic server, a quinn client.

    The config is the shipped one with only its first test kept (the second
    runs quic_go beside the Ivy tester) and its output and storage paths moved
    under the test's directory. The client's entrypoint is rendered with the
    picoquic server as its peer, and the client requests the server on the
    port the server publishes.
    """
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")
    config = yaml.safe_load(QUIC_MODERN_CONFIG.read_text())
    config["tests"] = config["tests"][:1]
    config["paths"]["output_dir"] = str(tmp_path / "outputs")
    config["paths"]["log_dir"] = str(tmp_path / "outputs" / "logs")
    config["observers"]["storage"]["storage_path"] = str(tmp_path / "storage")
    path = tmp_path / "modern.yaml"
    path.write_text(yaml.safe_dump(config))
    managers = managers_of(tmp_path, path)
    client = managers.pop("quinn_client")
    [server] = managers.values()
    command = client.generate_run_command()
    port = urlparse(quinn_options(command)["url"]).port

    lines = render_entrypoint(tmp_path, client, [server]).split("\n")

    assert server.service_name == "picoquic_server"
    assert client.service_config_to_test.protocol.target == "picoquic_server"
    assert f"{port}:{port}" in server.service_config_to_test.ports
    ldd = (
        f'ldd {QUINN_CLIENT} >> "$RUNTIME_DIR/ldd_output.log" '
        '2>> "$RUNTIME_DIR/ldd_error.log"'
    )
    assert lines.count(ldd) == 1
    assert (
        f'FULL_CMD="{QUINN_CLIENT} --insecure '
        'https://picoquic_server:4443/index.html"'
    ) in lines


def test_the_quinn_version_config_runs_the_built_binaries():
    config = yaml.safe_load((QUINN / "version_configs" / "rfc9000.yaml").read_text())

    assert config["commit"] == QUINN_COMMIT
    for role, binary in (("server", QUINN_SERVER), ("client", QUINN_CLIENT)):
        block = config[role]
        path = posixpath.join(block["binary"]["dir"], block["binary"]["name"])
        assert posixpath.normpath(path) == binary, role
    # The client skips the certificate check with its copy's --insecure.
    assert shlex.split(config["client"]["protocol"]["additional_parameters"]) == [
        "--insecure"
    ]


def test_the_quinn_client_copy_adds_insecure_to_the_pinned_options():
    # The copy's options are the pinned client's (quinn/examples/client.rs:23-48)
    # and --insecure, whose arm builds the client's TLS configuration with a
    # verifier that accepts any server certificate.
    text = QUINN_CLIENT_SOURCE.read_text()
    insecure = text.index("if options.insecure {")
    insecure_arm = text[insecure : text.index("} else {", insecure)]

    assert re.findall(r'#\[clap\(long = "([a-z-]+)"', text) == [
        flags[-1][2:] for flags, _ in QUINN_PROGRAM_OPTIONS["client"]
    ]
    assert ".dangerous()" in insecure_arm
    assert (
        ".with_custom_certificate_verifier(SkipServerVerification::new())"
        in insecure_arm
    )


def quinn_build_stage(name):
    """Return a quinn build file's instructions up to its first cargo build."""
    steps = instructions(QUINN / name)
    return steps[: first_run(steps, "cargo build") + 1]


@pytest.mark.parametrize("name", QUINN_DOCKERFILES)
def test_the_quinn_build_file_text_builds_the_binaries_the_commands_run(tmp_path, name):
    managers = build(tmp_path, "quinn", "quinn")
    stage = quinn_build_stage(name)
    clone = first_run(stage, "git clone")
    clone_commands = run_commands(stage[clone : clone + 1])
    [copy] = [
        index
        for index, step in enumerate(stage)
        if step.startswith("COPY ") and "client.rs" in step
    ]
    source, destination = stage[copy].split()[1:]
    build_commands = run_commands(stage[-1:])
    workdirs = [step for step in stage if step.startswith("WORKDIR ")]
    in_tree = ["cd", QUINN_TREE] in build_commands or (
        workdirs[-1:] == [f"WORKDIR {QUINN_TREE}"]
    )

    assert ["git", "checkout", QUINN_COMMIT] in clone_commands
    # The submodule update runs after the checkout: no comment ends the RUN
    # before it.
    assert clone_commands[-1] == ["git", "submodule", "update", "--init", "--recursive"]
    # The client copy replaces the clone's example client before the build.
    assert clone < copy < len(stage) - 1
    assert (QUINN / source).resolve() == QUINN_CLIENT_SOURCE.resolve()
    assert destination == QUINN_CLIENT_EXAMPLE
    assert ["cargo", "build", "--locked", "--examples"] in build_commands
    assert in_tree
    built = {
        posixpath.join(QUINN_TREE, "target", "debug", "examples", example)
        for example in ("server", PurePosixPath(destination).stem)
    }
    assert {
        manager.generate_run_command()["command_binary"]
        for manager in managers.values()
    } == built


@pytest.mark.parametrize("name", QUINN_DOCKERFILES)
def test_the_quinn_build_file_text_masks_no_failed_build_step(name):
    # A failed clone, checkout, submodule update or build fails the image;
    # only the test run's failure is ignored.
    steps = instructions(QUINN / name)
    commands = [
        command
        for needle in ("git clone", "cargo build")
        for command in steps[first_run(steps, needle)][len("RUN ") :].split("&&")
        if "cargo test" not in command
    ]

    assert [command for command in commands if "||" in command or ";" in command] == []
    assert "cargo test || true" in " ".join(steps)


@pytest.mark.parametrize("name", QUINN_DOCKERFILES)
def test_the_quinn_build_file_text_writes_the_object_the_client_requests(
    tmp_path, name
):
    # quinn's client requests GET /index.html; the server answers with the
    # file of that path under the directory it serves.
    managers = build(tmp_path, "quinn", "quinn")
    root = quinn_options(managers["quinn_server"].generate_run_command())["root"]
    url = quinn_options(managers["quinn_client"].generate_run_command())["url"]
    commands = build_commands(instructions(QUINN / name))
    target = root + urlparse(url).path

    [write] = [
        index
        for index, (_, words) in enumerate(commands)
        if len(words) >= 3 and words[-2:] == [">", target]
    ]
    made_before = [
        path_of(directory, word)
        for directory, words in commands[:write]
        if words[:2] == ["mkdir", "-p"]
        for word in words[2:]
    ]
    # The file and every directory above it, each of which a later rm, rmdir,
    # unlink, mv or find -delete could take away.
    held = [target, *(str(parent) for parent in PurePosixPath(target).parents)]
    taken_after = [
        words
        for directory, words in commands[write + 1 :]
        if any(takes_away(directory, word, held) for word in removed_words(words))
    ]

    assert root == QUINN_ROOT
    assert urlparse(url).path == "/index.html"
    # The file is written into a directory the image has already made.
    assert root in made_before
    # No later step removes or moves the file, or a directory above it.
    assert taken_after == []


# --- quic_go -------------------------------------------------------------------

QUIC_GO = QUIC_IUTS / "quic_go"
QUIC_GO_TREE = "/opt/quic-go"
# PANTHER's server and client mains inside the quic-go tree. The image builds
# the server; it copies the client main but does not build it.
QUIC_GO_SERVER = "/opt/quic-go/server/server"
QUIC_GO_CLIENT = "/opt/quic-go/client/client"
QUIC_GO_RELEASE = "v0.45.2"
QUIC_GO_SERVER_SOURCE = QUIC_GO / "file_to_change" / "rfc9000-2" / "go_server"
QUIC_GO_CLIENT_SOURCE = QUIC_GO / "file_to_change" / "rfc9000-2" / "go_client"
# The flags of PANTHER's mains, by name, and whether each takes a value
# (go_server/main.go:24-27 and go_client/main.go:51-56). Go's flag package
# makes a main exit with status 2 on a flag it does not define and on a flag
# missing its value, and stops at the first argument that is not a flag: the
# server takes no positional argument, the client the server's address and
# port.
QUIC_GO_PROGRAM_FLAGS = {
    "server": {"c": True, "k": True, "p": True, "r": False},
    "client": {"v": False, "P": False, "V": False, "X": True, "R": False},
}
QUIC_GO_POSITIONALS = {"server": 0, "client": 2}
# The flags and positional arguments each shipped command passes.
QUIC_GO_SERVER_ARGUMENTS = (
    {"c": "/certs/cert.pem", "k": "/certs/priv.key", "p": "4443"},
    [],
)
QUIC_GO_CLIENT_ARGUMENTS = ({}, ["quic_go_server", "4443"])


def quic_go_arguments(command):
    """Return the flags and positional arguments a quic-go main reads.

    The main is the command's binary. Its arguments are read the way Go's
    flag package reads them: ``-name``, ``--name``, ``-name=value``, a value
    flag's value in the next argument, and the first argument that is not a
    flag (or ``--``) ending the flags. A flag the main does not define, a
    value flag without its value, or a count of positional arguments other
    than the main's fails the assertion.
    """
    program = posixpath.basename(command["command_binary"])
    table = QUIC_GO_PROGRAM_FLAGS[program]
    words = shlex.split(command["command_args"])
    flags = {}
    while words and len(words[0]) > 1 and words[0].startswith("-"):
        word = words.pop(0)
        if word == "--":
            break
        name = word[2:] if word.startswith("--") else word[1:]
        assert name and name[0] not in "-=", f"bad flag syntax: {word}"
        value = None
        if "=" in name:
            name, value = name.split("=", 1)
        assert name in table, f"flag provided but not defined: -{name}"
        if table[name] and value is None:
            assert words, f"flag needs an argument: -{name}"
            value = words.pop(0)
        flags[name] = True if value is None else value
    assert len(words) == QUIC_GO_POSITIONALS[program], words
    return flags, words


def _with_quic_go_block(manager, role, change):
    """Apply ``change`` to a copy of a quic_go manager's version config block."""
    implementation = manager.service_config_to_test.implementation
    version_config = copy.deepcopy(implementation.version_config)
    change(version_config[role])
    implementation.version_config = version_config


def test_the_quic_go_server_runs_its_built_server_binary(tmp_path):
    server = build(tmp_path, "quic_go", "quic_go")["quic_go_server"]
    server.service_config_to_test.timeout = 37

    command = server.generate_run_command()

    assert command["command_binary"] == QUIC_GO_SERVER
    assert command["working_dir"] == QUIC_GO_TREE
    assert command["environment"] == {}
    assert command["timeout"] == 37
    assert quic_go_arguments(command) == QUIC_GO_SERVER_ARGUMENTS
    assert server.initialize_commands()["run_cmd"] == command


def test_the_quic_go_client_requests_the_server(tmp_path):
    client = build(tmp_path, "quic_go", "quic_go")["quic_go_client"]
    client.service_config_to_test.timeout = 37

    command = client.generate_run_command()

    assert command["command_binary"] == QUIC_GO_CLIENT
    assert command["working_dir"] == QUIC_GO_TREE
    assert command["environment"] == {}
    assert command["timeout"] == 37
    assert quic_go_arguments(command) == QUIC_GO_CLIENT_ARGUMENTS
    assert client.initialize_commands()["run_cmd"] == command


def test_a_quic_go_peer_runs_the_client_binary(tmp_path):
    client = build(tmp_path, "quic_go", "quic_go")["quic_go_client"]
    client.service_config_to_test.protocol.role = ProtocolRole.PEER

    command = client.generate_run_command()

    assert command["command_binary"] == QUIC_GO_CLIENT
    assert quic_go_arguments(command) == QUIC_GO_CLIENT_ARGUMENTS


def test_a_quic_go_server_that_generates_certificates_loads_the_mounted_pair(
    tmp_path,
):
    # The compose environment mounts the generated certificate and key in
    # /opt/certs only when the service generates certificates; otherwise the
    # server loads the pair the image copies to /certs.
    server = build(
        tmp_path,
        "quic_go",
        "quic_go",
        server_fields={"generate_new_certificates": "true"},
    )["quic_go_server"]

    command = server.generate_run_command()

    assert quic_go_arguments(command) == (
        {"c": "/opt/certs/cert.pem", "k": "/opt/certs/key.pem", "p": "4443"},
        [],
    )


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_rfc9000_quic_go_blocks_render_without_a_warning(
    tmp_path, warnings_of, role
):
    manager = build(tmp_path, "quic_go", "quic_go")[f"quic_go_{role}"]
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert (
        command["command_binary"]
        == {
            "server": QUIC_GO_SERVER,
            "client": QUIC_GO_CLIENT,
        }[role]
    )
    assert warnings == []


def test_without_a_version_quic_go_uses_the_rfc9000_defaults(tmp_path, warnings_of):
    # Without protocol.version the version config is rfc9000's; without that
    # one, the plugin's own defaults render the same command.
    managers = build(tmp_path, "quic_go", "quic_go", version=None)
    rfc9000 = yaml.safe_load((QUIC_GO / "version_configs" / "rfc9000.yaml").read_text())
    for name, binary, expected in (
        ("quic_go_server", QUIC_GO_SERVER, QUIC_GO_SERVER_ARGUMENTS),
        ("quic_go_client", QUIC_GO_CLIENT, QUIC_GO_CLIENT_ARGUMENTS),
    ):
        manager = managers[name]
        implementation = manager.service_config_to_test.implementation
        assert implementation.version_config == rfc9000
        implementation.version_config = {}
        warnings = warnings_of(manager)

        command = manager.generate_run_command()

        assert command["command_binary"] == binary, name
        assert quic_go_arguments(command) == expected, name
        assert warnings == []
        # The same command as the rfc9000 version config's.
        implementation.version_config = rfc9000
        assert manager.generate_run_command() == command, name


def test_a_quic_go_server_block_is_used_as_it_stands(tmp_path):
    server = build(tmp_path, "quic_go", "quic_go")["quic_go_server"]
    _with_quic_go_block(
        server,
        "server",
        lambda block: block.update(
            {
                "protocol": {"additional_parameters": "-r"},
                "binary": {"dir": "/srv/quic-go/", "name": "bin/../server"},
                "network": {"port": 5443},
            }
        ),
    )

    command = server.generate_run_command()

    assert command["command_binary"] == "/srv/quic-go/server"
    assert command["working_dir"] == "/srv/quic-go"
    assert quic_go_arguments(command) == (
        {"c": "/certs/cert.pem", "k": "/certs/priv.key", "p": "5443", "r": True},
        [],
    )


def test_a_quic_go_client_block_is_used_as_it_stands(tmp_path):
    client = build(tmp_path, "quic_go", "quic_go")["quic_go_client"]
    _with_quic_go_block(
        client,
        "client",
        lambda block: block.update(
            {
                "protocol": {"additional_parameters": "-v -X /app/logs/keys.log"},
                "binary": {"dir": "/srv/quic-go", "name": "client"},
                "network": {"port": "5443"},
            }
        ),
    )

    command = client.generate_run_command()

    assert command["command_binary"] == "/srv/quic-go/client"
    # The flags come before the address and the port, where Go reads them.
    assert quic_go_arguments(command) == (
        {"v": True, "X": "/app/logs/keys.log"},
        ["quic_go_server", "5443"],
    )


@pytest.mark.parametrize(
    ("change", "keys"),
    [
        (lambda block: _drop(block, "binary"), ["binary.dir", "binary.name"]),
        (
            lambda block: _set(block, "binary", "/opt/quic-go"),
            ["binary.dir", "binary.name"],
        ),
        (lambda block: _drop(block, "binary.dir"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", ""), ["binary.dir"]),
        # The binary is the command's, which the entrypoint checks with ldd:
        # the directory must be absolute, so the binary's path is too.
        (lambda block: _set(block, "binary.dir", "opt/quic-go"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", "/opt/my quic-go"), ["binary.dir"]),
        (lambda block: _set(block, "binary.dir", "/opt/$HOME"), ["binary.dir"]),
        (lambda block: _set(block, "binary.name", 0), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "server main"), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "a`id`"), ["binary.name"]),
        # A name that leaves the directory, or makes the binary the directory
        # itself or one above it.
        (lambda block: _set(block, "binary.name", "/usr/bin/server"), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "."), ["binary.name"]),
        (lambda block: _set(block, "binary.name", "server/../.."), ["binary.name"]),
        (lambda block: _drop(block, "network"), ["network.port"]),
        (lambda block: _set(block, "network.port", 0), ["network.port"]),
        (lambda block: _set(block, "network.port", 65536), ["network.port"]),
        (lambda block: _set(block, "network.port", "44x3"), ["network.port"]),
        (lambda block: _set(block, "network.port", True), ["network.port"]),
        (lambda block: _set(block, "network.port", "000004443"), ["network.port"]),
    ],
    ids=[
        "no-binary",
        "binary-as-text",
        "no-dir",
        "empty-dir",
        "relative-dir",
        "dir-with-space",
        "dir-with-dollar",
        "non-text-name",
        "name-with-space",
        "name-with-backquote",
        "absolute-name",
        "dot-name",
        "name-above-the-directory",
        "no-network",
        "port-zero",
        "port-above-65535",
        "port-not-a-number",
        "port-boolean",
        "port-of-nine-digits",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_partial_quic_go_block_takes_each_missing_piece_from_the_defaults(
    tmp_path, warnings_of, role, change, keys
):
    manager = build(tmp_path, "quic_go", "quic_go")[f"quic_go_{role}"]
    expected = manager.generate_run_command()
    _with_quic_go_block(manager, role, change)
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command == expected
    assert len(warnings) == len(keys)
    for key, message in zip(keys, warnings):
        assert f"no usable {key} " in message
        assert f"quic_go_{role}" in message


@pytest.mark.parametrize(
    ("change", "warned"),
    [
        (lambda block: _drop(block, "protocol"), True),
        (lambda block: _set(block, "protocol", None), True),
        (lambda block: _drop(block, "protocol.additional_parameters"), True),
        (lambda block: _set(block, "protocol.additional_parameters", None), True),
        # An empty text is set: the block passes nothing on purpose.
        (lambda block: _set(block, "protocol.additional_parameters", ""), False),
    ],
    ids=[
        "no-protocol",
        "null-protocol",
        "no-additional-parameters",
        "null-additional-parameters",
        "empty-additional-parameters",
    ],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quic_go_block_without_additional_parameters_passes_none_with_a_warning(
    tmp_path, warnings_of, role, change, warned
):
    manager = build(tmp_path, "quic_go", "quic_go")[f"quic_go_{role}"]
    expected = manager.generate_run_command()
    _with_quic_go_block(manager, role, change)
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command == expected
    assert len(warnings) == (1 if warned else 0)
    for message in warnings:
        assert f"quic_go_{role}" in message
        assert f"{role} block has no protocol.additional_parameters" in message


@pytest.mark.parametrize("value", ["-v '", 10, 0, False, [], {}])
@pytest.mark.parametrize("role", ["server", "client"])
def test_an_unusable_quic_go_additional_parameters_names_the_service_and_the_value(
    tmp_path, role, value
):
    manager = build(tmp_path, "quic_go", "quic_go")[f"quic_go_{role}"]
    _with_quic_go_block(
        manager,
        role,
        lambda block: _set(block, "protocol.additional_parameters", value),
    )

    with pytest.raises(ValueError) as raised:
        manager.generate_run_command()

    message = str(raised.value)
    assert f"quic_go_{role}" in message
    assert f"{role} additional_parameters {value!r}" in message


@pytest.mark.parametrize("value", ["-r", ["-r"], 0])
def test_a_quic_go_protocol_that_is_not_a_mapping_names_the_service_and_the_value(
    tmp_path, value
):
    server = build(tmp_path, "quic_go", "quic_go")["quic_go_server"]
    _with_quic_go_block(server, "server", lambda block: _set(block, "protocol", value))

    with pytest.raises(ValueError) as raised:
        server.generate_run_command()

    message = str(raised.value)
    assert "quic_go_server" in message
    assert f"server protocol {value!r} is not a mapping" in message


@pytest.mark.parametrize(
    "value",
    [None, {}, "-r", ["-r"], 0],
    ids=["null", "empty", "text", "list", "zero"],
)
@pytest.mark.parametrize("role", ["server", "client"])
def test_a_quic_go_role_block_that_is_not_a_non_empty_mapping_is_named_in_a_warning(
    tmp_path, warnings_of, role, value
):
    manager = build(tmp_path, "quic_go", "quic_go")[f"quic_go_{role}"]
    expected = manager.generate_run_command()
    implementation = manager.service_config_to_test.implementation
    implementation.version_config = {
        **copy.deepcopy(implementation.version_config),
        role: value,
    }
    warnings = warnings_of(manager)

    command = manager.generate_run_command()

    assert command == expected
    assert len(warnings) == 1
    assert f"quic_go_{role}" in warnings[0]
    assert f"{role} block ({value!r})" in warnings[0]


@pytest.mark.parametrize(
    ("target", "address"),
    [
        # The client writes its address into https://<address>:<port>/ as it
        # stands, so an IPv6 address goes in brackets.
        ("fd00::5", "[fd00::5]"),
        ("[fd00::5]", "[fd00::5]"),
        ("10.0.0.5", "10.0.0.5"),
        ("srv-1.example", "srv-1.example"),
        ("quic_go_server", "quic_go_server"),
        ("123", "123"),
    ],
    ids=[
        "bare-ipv6",
        "bracketed-ipv6",
        "ipv4",
        "dotted-name",
        "compose-name",
        "digits-name",
    ],
)
def test_the_quic_go_client_passes_its_target_as_the_address(
    tmp_path, warnings_of, target, address
):
    client = build(tmp_path, "quic_go", "quic_go")["quic_go_client"]
    client.service_config_to_test.protocol.target = target
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert quic_go_arguments(command) == ({}, [address, "4443"])
    assert warnings == []


@pytest.mark.parametrize(
    "target",
    [
        "fe80::1%eth0",
        "[fe80::1%eth0]",
        "srv:4443",
        "[10.0.0.5]",
        "[fd00::5",
        "srv$HOME",
        "srv@evil",
        "a/b",
        "srv?x",
        "srv#x",
        "srv x",
        " ",
        "srv\n",
        # Go's flag parsing would read an address starting with '-' as a flag.
        "-v",
        ".",
        "..",
        "a..b",
        "999.1.1.1",
        "1.2.3",
    ],
    ids=[
        "ipv6-named-zone",
        "bracketed-ipv6-named-zone",
        "name-with-port",
        "bracketed-ipv4",
        "unclosed-bracket",
        "dollar-sign",
        "userinfo",
        "slash",
        "question-mark",
        "hash",
        "inner-space",
        "blank",
        "trailing-newline",
        "leading-dash",
        "dot",
        "two-dots",
        "empty-label",
        "dotted-number-out-of-range",
        "three-part-dotted-number",
    ],
)
def test_a_quic_go_target_that_is_not_a_host_or_an_address_is_not_passed(
    tmp_path, warnings_of, target
):
    client = build(tmp_path, "quic_go", "quic_go")["quic_go_client"]
    client.service_config_to_test.protocol.target = target
    warnings = warnings_of(client)

    command = client.generate_run_command()

    assert quic_go_arguments(command) == ({}, ["localhost", "4443"])
    assert warnings == [
        f"quic_go_client: the configuration's protocol.target {target!r} is not "
        "a host name, an IPv4 address or an IPv6 address without a zone id; the "
        "default 'localhost' applies"
    ]


@pytest.mark.parametrize("role", ["server", "client"])
def test_the_quic_go_command_reaches_the_entrypoint_with_its_built_binary(
    tmp_path, role
):
    # The text the entrypoint runs; what bash -c makes of it in the image is
    # read when the image runs.
    managers = build(tmp_path, "quic_go", "quic_go")
    manager = managers.pop(f"quic_go_{role}")
    command = manager.generate_run_command()
    binary = {"server": QUIC_GO_SERVER, "client": QUIC_GO_CLIENT}[role]

    lines = render_entrypoint(tmp_path, manager, list(managers.values())).split("\n")

    ldd = (
        f'ldd {binary} >> "$RUNTIME_DIR/ldd_output.log" '
        '2>> "$RUNTIME_DIR/ldd_error.log"'
    )
    assert lines.count(ldd) == 1
    assert f'FULL_CMD="{binary} {command["command_args"]}"' in lines


def test_the_quic_go_version_config_runs_the_built_binaries():
    config = yaml.safe_load((QUIC_GO / "version_configs" / "rfc9000.yaml").read_text())

    assert config["commit"] == QUIC_GO_RELEASE
    for role, binary in (("server", QUIC_GO_SERVER), ("client", QUIC_GO_CLIENT)):
        block = config[role]
        path = posixpath.join(block["binary"]["dir"], block["binary"]["name"])
        assert posixpath.normpath(path) == binary, role
        assert block["protocol"]["additional_parameters"] == "", role


def test_the_quic_go_mains_define_the_flags_the_commands_read():
    # The option table above is read from PANTHER's mains.
    for role, source in (
        ("server", QUIC_GO_SERVER_SOURCE),
        ("client", QUIC_GO_CLIENT_SOURCE),
    ):
        text = (source / "main.go").read_text()
        defined = re.findall(r'^\s*\w+ := flag\.(\w+)\("(\w+)"', text, re.MULTILINE)

        assert {name: kind != "Bool" for kind, name in defined} == (
            QUIC_GO_PROGRAM_FLAGS[role]
        ), role


def quic_go_build_stage():
    """Return quic_go's buildkit file's instructions up to its first go build."""
    steps = instructions(QUIC_GO / "Dockerfile.buildkit")
    return steps[: first_run(steps, "go build") + 1]


def test_the_quic_go_build_file_text_builds_the_server_the_server_command_runs(
    tmp_path,
):
    server = build(tmp_path, "quic_go", "quic_go")["quic_go_server"]
    stage = quic_go_build_stage()
    clone = first_run(stage, "git clone")
    clone_commands = run_commands(stage[clone : clone + 1])
    copies = {
        step.split()[2]: step.split()[1] for step in stage if step.startswith("COPY ")
    }
    build_commands = run_commands(stage[-1:])
    workdirs = [step for step in stage if step.startswith("WORKDIR ")]

    assert ["git", "checkout", QUIC_GO_RELEASE] in clone_commands
    assert clone_commands[-1] == ["git", "submodule", "update", "--init", "--recursive"]
    # The server main lies inside the clone, where its quic-go imports resolve.
    source = copies[f"{QUIC_GO_TREE}/server/main.go"]
    assert (QUIC_GO / source).resolve() == (QUIC_GO_SERVER_SOURCE / "main.go").resolve()
    # The image's certificate pair, which the server loads by default.
    assert copies["/certs/cert.pem"] == "file_to_change/cert.pem"
    assert copies["/certs/priv.key"] == "file_to_change/priv.key"
    assert workdirs[-1] == f"WORKDIR {QUIC_GO_TREE}"
    assert build_commands == [["go", "build", "-o", "server/server", "server/main.go"]]
    # cgo is on when the server is built: the entrypoint's ldd check refuses a
    # static binary.
    assert env_values(stage, "CGO_ENABLED")[-1:] == ["1"]
    assert "CGO_ENABLED=" not in stage[-1]
    assert server.generate_run_command()["command_binary"] == posixpath.join(
        QUIC_GO_TREE, "server", "server"
    )


def env_values(steps, name):
    """Return each value the ENV steps set a variable to, in order.

    Only the ``ENV name=value`` form is read; a step may set several.
    """
    return [
        value
        for step in steps
        if step.startswith("ENV ")
        for key, _, value in (
            word.partition("=") for word in shlex.split(step[len("ENV ") :])
        )
        if key == name
    ]


def test_the_quic_go_image_is_labelled_with_the_release_it_checks_out():
    steps = instructions(QUIC_GO / "Dockerfile.buildkit")

    assert f'LABEL version="{QUIC_GO_RELEASE}"' in steps[from_steps(steps)[-1] :]


def test_quic_go_reports_no_http3_and_no_qlog(tmp_path):
    # PANTHER's mains serve and request HTTP/0.9 only, and neither writes a
    # qlog.
    server = build(tmp_path, "quic_go", "quic_go")["quic_go_server"]

    features = server.get_supported_features()

    assert features["http3"] is False
    assert features["qlog"] is False


def test_the_quic_go_build_file_text_masks_no_failed_build_step():
    # A failed clone, checkout, submodule update or build fails the image.
    steps = instructions(QUIC_GO / "Dockerfile.buildkit")
    commands = [
        command
        for needle in ("git clone", "go build", "https://go.dev/dl/")
        for command in steps[first_run(steps, needle)][len("RUN ") :].split("&&")
        if "esac" not in command and "case " not in command
    ]

    assert [command for command in commands if "||" in command or ";" in command] == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="the client main is not built: read against v0.45.2, it uses "
    "quic.Config fields that release does not have",
)
def test_the_quic_go_build_file_text_builds_the_client_the_client_command_runs(
    tmp_path,
):
    client = build(tmp_path, "quic_go", "quic_go")["quic_go_client"]
    steps = instructions(QUIC_GO / "Dockerfile.buildkit")
    built = [
        command for command in run_commands(steps) if command[:2] == ["go", "build"]
    ]

    assert client.generate_run_command()["command_binary"] == QUIC_GO_CLIENT
    assert ["go", "build", "-o", "client/client", "client/main.go"] in built


def test_the_shipped_quic_go_server_reaches_the_entrypoint_beside_the_ivy_client(
    tmp_path, monkeypatch
):
    """The shipped modern QUIC config's second test: a quic_go server, an Ivy client.

    The config is the shipped one with only its second test kept and its
    output and storage paths moved under the test's directory. The server's
    entrypoint is rendered with the Ivy client as its peer.
    """
    pytest.importorskip("panther.plugins.services.testers.panther_ivy.panther_ivy")
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")
    config = yaml.safe_load(QUIC_MODERN_CONFIG.read_text())
    config["tests"] = config["tests"][1:2]
    config["paths"]["output_dir"] = str(tmp_path / "outputs")
    config["paths"]["log_dir"] = str(tmp_path / "outputs" / "logs")
    config["observers"]["storage"]["storage_path"] = str(tmp_path / "storage")
    path = tmp_path / "modern.yaml"
    path.write_text(yaml.safe_dump(config))
    managers = managers_of(tmp_path, path)
    server = managers.pop("quic_go_server")
    [client] = managers.values()
    command = server.generate_run_command()

    lines = render_entrypoint(tmp_path, server, [client]).split("\n")

    assert client.service_name == "ivy_client"
    assert client.service_config_to_test.protocol.target == "quic_go_server"
    assert command["command_binary"] == QUIC_GO_SERVER
    ldd = (
        f'ldd {QUIC_GO_SERVER} >> "$RUNTIME_DIR/ldd_output.log" '
        '2>> "$RUNTIME_DIR/ldd_error.log"'
    )
    assert lines.count(ldd) == 1
    assert (
        f'FULL_CMD="{QUIC_GO_SERVER} -c /certs/cert.pem -k /certs/priv.key -p 4443"'
    ) in lines

"""Docker Compose gives PANTHER's certificate pair to each service that reads it.

A service is given the pair (cert.pem and key.pem, generated once in the output
directory's certs folder, which is mounted at /opt/certs) when it sets
generate_new_certificates, or when its run command names /opt/certs and none of
its volumes mounts on that folder, on a path in it, or on /opt, or could once a
variable in its container path is expanded.

The managers are real ones, built from a configuration load_full_config loads.
A stand-in openssl on PATH writes the two files; no Docker is needed.
"""

import contextlib
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.components.validators import BusinessRulesValidator
from panther.config.core.models.service import ServiceConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.certificate_pair import (
    mounts_in_the_one_container,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (  # noqa: E501
    DockerComposeOutputManager,
)

MANAGER_CLASSES = {
    "aioquic": "AioquicServiceManager",
    "lsquic": "LsquicServiceManager",
    "mvfst": "MvfstServiceManager",
    "picoquic": "PicoquicServiceManager",
    "picoquic_shadow": "PicoquicShadowServiceManager",
    "quant": "QuantServiceManager",
    "quic_go": "QuicGoServiceManager",
    "quiche": "QuicheServiceManager",
    "quinn": "QuinnServiceManager",
}

PAIR = """logging:
  level: ERROR
paths:
  output_dir: "{output_dir}"
docker:
  force_build_docker_image: false
tests:
  - name: "certificates"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: {server}
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
        ports:
          - "4443:4443/udp"
{server_fields}
      client:
        implementation:
          name: {client}
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server
{client_fields}
    steps:
      wait: 5
"""

OPENSSL = """#!/bin/sh
while [ $# -gt 0 ]; do
  case "$1" in
    -keyout|-out) echo made > "$2"; shift ;;
  esac
  shift
done
"""


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    """Keep the home under tmp_path, Docker unreachable and openssl a stand-in."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    folder = tmp_path / "bin"
    folder.mkdir()
    openssl = folder / "openssl"
    openssl.write_text(OPENSSL)
    openssl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Start and end each test with no shared event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def _fields(fields):
    return "".join(f"        {key}: {value}\n" for key, value in fields.items())


def build(tmp_path, server, client, server_fields=None, client_fields=None):
    """Return the real managers of a server and a client, by service name."""
    path = tmp_path / "pair.yaml"
    path.write_text(
        PAIR.format(
            output_dir=tmp_path / "outputs",
            server=server,
            client=client,
            server_fields=_fields(server_fields or {}),
            client_fields=_fields(client_fields or {}),
        )
    )
    _, experiment = ConfigurationManager().load_full_config(str(path))
    [test] = experiment.tests
    managers = {}
    for name, config in test.services.items():
        implementation = config.implementation.name
        module = importlib.import_module(
            f"panther.plugins.services.iut.quic.{implementation}.{implementation}"
        )
        managers[name] = getattr(module, MANAGER_CLASSES[implementation])(
            service_config_to_test=config,
            service_type="iut",
            protocol=config.protocol,
            implementation_name=implementation,
            event_manager=EventManager(),
        )
    return managers


@contextlib.contextmanager
def environment_of(tmp_path, managers):
    """Give the managers' Docker Compose environment, the host's checks patched."""
    events = EventManager()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = list(managers.values())
    env.initialize(None, out_dir, events, None)
    with (
        patch("panther.core.docker_builder.DockerBuilder") as builder,
        patch.object(env.port_manager, "check_port_availability"),
        patch.object(env.output_manager, "check_disk_space"),
    ):
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        yield env, out_dir


def compose_file(tmp_path, managers):
    """Prepare the environment and render its files, as a run does before compose up.

    Returns:
        The compose file, read.
    """
    with environment_of(tmp_path, managers) as (env, out_dir):
        env.prepare_environment()
        env.generate_environment_services(
            paths={
                "output_dir": str(out_dir),
                "log_dir": str(out_dir / "logs"),
                "template_dir": "t",
            },
            timestamp="run_timestamp",
        )
    return yaml.safe_load(Path(env.services_network_config_file_path).read_text())


def deploy(tmp_path, managers):
    """Render the managers' files.

    Returns:
        The names of the services whose compose entry mounts the certificate
        folder, and the names of the files made in it (None without a folder).
    """
    compose = compose_file(tmp_path, managers)
    certificates = tmp_path / "out" / "certs"
    mount = f"{os.path.realpath(certificates)}:/opt/certs"
    mounted = [
        name
        for name, service in compose["services"].items()
        if mount in service["volumes"]
    ]
    files = (
        sorted(path.name for path in certificates.iterdir())
        if certificates.exists()
        else None
    )
    return mounted, files


PAIR_FILES = ["cert.pem", "key.pem"]


def _with_its_own_pair(tmp_path, folder="/opt/certs", **fields):
    """Return a quant server and client, the server with a pair of the user's own.

    Args:
        tmp_path: Where the two files and the configuration are written.
        folder: The container folder the server reads the two in.
        **fields: More settings of the server.

    Returns:
        The managers, and the two mounts of the server's files.
    """
    mine = tmp_path / "mine"
    mine.mkdir()
    for name in PAIR_FILES:
        (mine / name).write_text("mine")
    settings = {
        name.partition(".")[0]: {
            "file": f"{folder}/{name}",
            "local_file": str(mine / name),
        }
        for name in PAIR_FILES
    }
    fields["version"] = json.dumps({"server": {"certificates": settings}})
    managers = build(tmp_path, "quant", "quant", server_fields=fields)
    return managers, [f"{mine / name}:{folder}/{name}:ro" for name in PAIR_FILES]


@pytest.mark.parametrize("setting", ["true", "false"])
def test_a_quant_servers_own_pair_is_mounted_over_panthers(tmp_path, setting):
    # Docker mounts the two files after the folder they lie in, so the server
    # reads them with the setting too; the pair in the folder stays PANTHER's.
    managers, own = _with_its_own_pair(tmp_path, generate_new_certificates=setting)

    services = compose_file(tmp_path, managers)["services"]

    folder = tmp_path / "out" / "certs"
    under_opt_certs = {
        name: [volume for volume in service["volumes"] if ":/opt/certs" in volume]
        for name, service in services.items()
    }
    if setting == "true":
        assert under_opt_certs == {
            "server": [f"{os.path.realpath(folder)}:/opt/certs", *own],
            "client": [],
        }
        assert [(folder / name).read_text() for name in PAIR_FILES] == ["made\n"] * 2
    else:
        assert under_opt_certs == {"server": own, "client": []}
        assert not folder.exists()


@pytest.mark.parametrize(
    ("folder", "fields", "given"),
    [
        ("/opt/certs", {"generate_new_certificates": "false"}, True),
        ("/opt/certs", {"generate_new_certificates": "true"}, True),
        ("/srv", {"generate_new_certificates": "false"}, False),
        ("/srv", {"generate_new_certificates": "true"}, True),
        # A command that names no certificate: PANTHER mounts no pair here.
        ("/opt/certs", {"command_override": "/bin/echo x"}, False),
    ],
    ids=["off", "on", "elsewhere-off", "elsewhere-on", "own-command"],
)
def test_where_volumes_are_ignored_a_quant_servers_own_pair_is_named(
    tmp_path, folder, fields, given
):
    managers, own = _with_its_own_pair(tmp_path, folder, **fields)
    logger = MagicMock()
    (tmp_path / "out").mkdir()

    mounts = mounts_in_the_one_container(
        list(managers.values()), tmp_path / "out", "Localhost", logger
    )

    assert mounts == [f"{tmp_path}/out/certs:/opt/server/certs"] * given
    [warning] = [call.args[0] for call in logger.warning.call_args_list]
    assert all(mount in warning for mount in own)


@pytest.mark.parametrize("setting", [None, "false"], ids=["unset", "false"])
def test_a_picoquic_server_is_given_the_pair_without_the_setting(tmp_path, setting):
    fields = {} if setting is None else {"generate_new_certificates": setting}
    managers = build(tmp_path, "picoquic", "picoquic", server_fields=fields)

    assert deploy(tmp_path, managers) == (["server"], PAIR_FILES)


@pytest.mark.parametrize(
    ("implementation", "expected"),
    [
        ("aioquic", ["server"]),
        ("lsquic", ["server"]),
        ("quant", ["server"]),
        ("quiche", ["server"]),
        ("quinn", ["server"]),
        # Its client's command passes the pair too.
        ("picoquic_shadow", ["server", "client"]),
        # quic_go's server loads its image's own pair, and mvfst's echo
        # programs are given none.
        ("quic_go", []),
        ("mvfst", []),
    ],
)
def test_the_pair_goes_to_the_services_whose_command_names_it(
    tmp_path, implementation, expected
):
    managers = build(tmp_path, implementation, implementation)

    files = PAIR_FILES if expected else None
    assert deploy(tmp_path, managers) == (expected, files)


def test_the_setting_mounts_the_pair_whatever_the_command_names(tmp_path):
    managers = build(
        tmp_path,
        "mvfst",
        "picoquic",
        client_fields={"generate_new_certificates": "true"},
    )

    assert deploy(tmp_path, managers) == (["client"], PAIR_FILES)


@pytest.mark.parametrize(
    "volumes",
    [
        '["/h/certs:/opt/certs:ro"]',
        '["/h/c.pem:/opt/certs/cert.pem", "/h/k.pem:/opt/certs/key.pem"]',
        '["/h/certs:/opt/./certs/"]',
        '["/h/opt:/opt"]',
        '["/opt/certs"]',
        # Docker Compose expands the variable at deploy, perhaps to the folder.
        '["/h/certs:/opt/$D"]',
        '["/h/certs:/$D"]',
    ],
    ids=[
        "folder",
        "both-files",
        "folder-spelled-otherwise",
        "parent",
        "anonymous",
        "variable-below-opt",
        "variable-below-root",
    ],
)
def test_a_volume_on_the_certificate_folder_wins(tmp_path, volumes):
    managers = build(
        tmp_path, "picoquic", "picoquic", server_fields={"volumes": volumes}
    )

    assert deploy(tmp_path, managers) == ([], None)


@pytest.mark.parametrize(
    "volumes",
    [
        '["/h/c:/opt/certs-old", "/opt/certs:/srv/c"]',
        '["/h/c:/srv/$D"]',
        '["/h/c:/opt/cert"]',
    ],
    ids=["other-folders", "variable-elsewhere", "start-of-its-name"],
)
def test_a_volume_beside_the_certificate_folder_leaves_the_pair_mounted(
    tmp_path, volumes
):
    managers = build(
        tmp_path, "picoquic", "picoquic", server_fields={"volumes": volumes}
    )

    assert deploy(tmp_path, managers) == (["server"], PAIR_FILES)


def test_a_failing_openssl_ends_the_run_while_the_environment_is_prepared(tmp_path):
    (tmp_path / "bin" / "openssl").write_text("#!/bin/sh\nexit 1\n")
    managers = build(tmp_path, "picoquic", "picoquic")

    with environment_of(tmp_path, managers) as (env, _):
        with pytest.raises(RuntimeError, match="ertificate generation"):
            env.prepare_environment()


def test_a_command_override_decides_like_a_generated_command(tmp_path):
    managers = build(
        tmp_path,
        "picoquic",
        "mvfst",
        server_fields={"command_override": '"/bin/echo no certificate"'},
        client_fields={
            "command_override": "'/bin/bash -c \"exec ./x --cert=/opt/certs/cert.pem\"'"
        },
    )

    assert deploy(tmp_path, managers) == (["client"], PAIR_FILES)


def _stand_in(command_args="", binary="", volumes=(), setting=False):
    return SimpleNamespace(
        service_name="server",
        volumes=list(volumes),
        run_cmd={"run_cmd": {"command_binary": binary, "command_args": command_args}},
        service_config_to_test=SimpleNamespace(generate_new_certificates=setting),
    )


def _given(tmp_path, *services):
    return DockerComposeOutputManager(tmp_path).services_given_certificates(
        list(services)
    )


@pytest.mark.parametrize(
    ("command_args", "given"),
    [
        ("-c /opt/certs/cert.pem", True),
        ("-c name,/opt/certs/cert.pem,/opt/certs/key.pem", True),
        ("--cert=/opt/certs/cert.pem", True),
        ("--cert '/opt/certs/cert.pem'", True),
        ('-c "cat </opt/certs/cert.pem|run"', True),
        ("--dir /opt/certs", True),
        ("--dir //opt/./certs/", True),
        # One row for each remaining word break.
        ('-c "/opt/certs/cert.pem"', True),
        ("cat x|/opt/certs/run", True),
        ("-c 'cd /opt/certs; run'", True),
        ("-c name:/opt/certs/cert.pem", True),
        ("(/opt/certs)", True),
        ("run >/opt/certs/log", True),
        ("x&/opt/certs/run", True),
        ("`/opt/certs/run`", True),
        ("{/opt/certs}", True),
        ("[/opt/certs]", True),
        ("@/opt/certs/cert.pem", True),
        # Not words of their own.
        ("-c/opt/certs/cert.pem", False),
        ("-c $CERTS/cert.pem", False),
        ("-c certs/cert.pem", False),
        ("-c /opt/certs/../other/cert.pem", False),
        ("-c /opt/certs-old/cert.pem", False),
        ("-c /srv/opt/certs/cert.pem", False),
        ("-c /certs/cert.pem", False),
        ("", False),
    ],
)
def test_the_command_is_read_word_by_word(tmp_path, command_args, given):
    service = _stand_in(command_args)

    assert _given(tmp_path, service) == (["server"] if given else [])


def test_the_binary_is_read_with_the_arguments(tmp_path):
    assert _given(tmp_path, _stand_in(binary="/opt/certs/run")) == ["server"]


def test_a_volume_given_as_a_dictionary_wins_too(tmp_path):
    reads = "-c /opt/certs/cert.pem"
    over = {"local": "/h/certs", "container": "/opt/certs:ro"}
    beside = {"local": "/h/data", "container": "/app/data"}

    assert _given(tmp_path, _stand_in(reads, volumes=[over])) == []
    assert _given(tmp_path, _stand_in(reads, volumes=[beside])) == ["server"]


@pytest.mark.parametrize("setting", [True, False], ids=["set", "not-set"])
def test_a_manager_without_a_command_or_volumes_follows_the_setting(tmp_path, setting):
    config = SimpleNamespace(generate_new_certificates=setting)
    services = [
        SimpleNamespace(service_name="bare", service_config_to_test=config),
        SimpleNamespace(
            service_name="empty",
            service_config_to_test=config,
            run_cmd={"run_cmd": None},
            volumes=None,
        ),
        SimpleNamespace(service_name="no-config"),
        SimpleNamespace(
            service_name="config-none",
            service_config_to_test=None,
            run_cmd=_stand_in("-c /opt/certs/cert.pem").run_cmd,
        ),
    ]

    assert _given(tmp_path, *services) == (["bare", "empty"] if setting else [])


@pytest.mark.parametrize("setting", [True, False], ids=["set", "not-set"])
def test_the_validator_has_no_note_on_the_pair(setting):
    config = ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "role": "server"},
        generate_new_certificates=setting,
    )

    assert BusinessRulesValidator().validate_service(config).warnings == []


def test_the_settings_description_says_when_the_pair_is_mounted():
    description = ServiceConfig.model_fields["generate_new_certificates"].description

    assert "even when this is false" in description
    assert "/opt/certs" in description
    assert "that volume then wins" in description
    assert "holds a $VAR" in description
    # Under the two environments that ignore volumes the pair is mounted too.
    assert "Localhost and Shadow mount no" not in description
    assert "/opt/<service>/certs" in description

"""Tests for AioquicConfig hierarchy, and what a manager says of its fields.

The managers are real ones, built from an AioquicConfig without a version
config, so their role blocks are the rfc9000 defaults: both programs run with
--legacy-http unless a field or a command_override says otherwise. The service
builder refuses the versions no aioquic image can be built for.
"""

import inspect
import logging
from pathlib import Path

import pytest

from panther.config import ConfigurationManager
from panther.config.core.components.builders import ServiceBuilder
from panther.config.core.models.service import ImplementationType, ServiceConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (  # noqa: E501
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)
from panther.plugins.services.iut.quic.aioquic.aioquic import AioquicServiceManager
from panther.plugins.services.iut.quic.aioquic.config_schema import AioquicConfig


def service_of(name, version):
    """Return the configuration of a QUIC server of this implementation."""
    return {
        "name": "server",
        "implementation": {"name": name, "type": "iut"},
        "protocol": {"name": "quic", "role": "server", "version": version},
    }


class TestAioquicConfigHierarchy:
    def test_isinstance_service_config(self):
        from panther.plugins.services.iut.quic.aioquic.config_schema import (
            AioquicConfig,
        )

        ac = AioquicConfig()
        assert isinstance(ac, ServiceConfig)

    def test_implementation_defaults(self):
        from panther.plugins.services.iut.quic.aioquic.config_schema import (
            AioquicConfig,
        )

        ac = AioquicConfig()
        assert ac.implementation.name == "aioquic"
        assert ac.implementation.type == ImplementationType.IUT

    def test_protocol_defaults(self):
        from panther.plugins.services.iut.quic.aioquic.config_schema import (
            AioquicConfig,
        )

        ac = AioquicConfig()
        assert ac.protocol.name == "quic"

    def test_plugin_specific_fields(self):
        from panther.plugins.services.iut.quic.aioquic.config_schema import (
            AioquicConfig,
        )

        ac = AioquicConfig()
        assert ac.server_root == "/var/www"
        assert ac.enable_http3 is True

    def test_inherits_docker_fields(self):
        from panther.plugins.services.iut.quic.aioquic.config_schema import (
            AioquicConfig,
        )

        ac = AioquicConfig()
        assert hasattr(ac, "docker_image")
        assert hasattr(ac, "build_from_source")

    def test_no_plugin_config_dict(self):
        from panther.plugins.services.iut.quic.aioquic.config_schema import (
            AioquicConfig,
        )

        assert "plugin_config" not in AioquicConfig.model_fields


@pytest.mark.parametrize("version", ["draft29", "draft27-vuln1", "draft27-vuln2"])
def test_a_version_whose_commit_aioquic_does_not_have_is_refused_by_name(version):
    ConfigurationManager()

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service_of("aioquic", version))

    assert str(refused.value) == (
        f"protocol.version {version!r}: the aioquic image cannot be built for it, "
        "because the aioquic project's repository does not have the commit its "
        "version file names; rfc9000 can be built"
    )


def test_an_unbuildable_version_is_not_offered_for_a_misspelt_one():
    ConfigurationManager()

    with pytest.raises(ValueError, match="; available versions: rfc9000$"):
        ServiceBuilder().build(service_of("aioquic", "draft-29"))


@pytest.mark.parametrize("version", ["draft29", "draft27-vuln1", "draft27-vuln2"])
def test_mvfsts_versions_of_the_same_names_still_load(version):
    ConfigurationManager()

    config = ServiceBuilder().build(service_of("mvfst", version))

    assert config.version.version == version


def test_each_unbuildable_version_has_a_version_file():
    folder = Path(inspect.getfile(AioquicConfig)).parent / "version_configs"
    versions = {file.stem for file in folder.glob("*.yaml")}

    assert versions - set(AioquicConfig.UNBUILDABLE_VERSIONS) == {"rfc9000"}
    assert set(AioquicConfig.UNBUILDABLE_VERSIONS) <= versions


SWITCHES = [
    "enable_http3",
    "enable_websockets",
    "enable_priority",
    "enable_push",
    "enable_datagram",
]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Start and end each test with no shared event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def manager_of(config):
    """Return the aioquic manager of a configuration."""
    return AioquicServiceManager(
        service_config_to_test=config,
        service_type="iut",
        protocol=config.protocol,
        implementation_name="aioquic",
        event_manager=EventManager(),
    )


def aioquic(role="server", **fields):
    """Return the manager of an aioquic service with these fields."""
    protocol = {"name": "quic", "version": "rfc9000", "role": role}
    if role == "client":
        protocol["target"] = "server"
    return manager_of(AioquicConfig(name=role, protocol=protocol, **fields))


@pytest.fixture
def warnings_of():
    """Return a function giving the warnings one generate_run_command() logs."""
    attached = []

    def record(manager):
        messages = []
        handler = logging.Handler(logging.WARNING)
        handler.emit = lambda entry: messages.append(entry.getMessage())
        manager.logger.addHandler(handler)
        attached.append((manager.logger, handler))
        manager.generate_run_command()
        return messages

    yield record
    for logger, handler in attached:
        logger.removeHandler(handler)


@pytest.mark.parametrize(
    ("role", "fields", "http3"),
    [
        ("server", {}, False),
        ("client", {}, False),
        ("client", {"client_legacy_http": False}, True),
        ("server", {"enable_http3": True}, False),
        ("client", {"client_legacy_http": False, "enable_http3": False}, True),
        ("server", {"command_override": "/bin/python s.py --port 4443"}, True),
        ("server", {"command_override": "/bin/python s.py --legacy-http"}, False),
        (
            "server",
            {"command_override": "/bin/bash -c 'exec python s.py --legacy-http'"},
            False,
        ),
        # An unmatched quote, which shlex refuses.
        ("server", {"command_override": "/bin/python it's --legacy-http"}, False),
        ("server", {"command_override": "/bin/python s.py --legacy-httpd"}, True),
        # One row for each remaining character that ends a word.
        (
            "server",
            {"command_override": '/bin/bash -c "exec python s.py --legacy-http"'},
            False,
        ),
        ("server", {"command_override": "/bin/sh `echo --legacy-http`"}, False),
        (
            "server",
            {"command_override": "/bin/bash -c 'python s.py --legacy-http; true'"},
            False,
        ),
        ("server", {"command_override": "/bin/python s.py --legacy-http&"}, False),
        ("server", {"command_override": "/bin/python s.py --legacy-http|cat"}, False),
        ("server", {"command_override": "/bin/bash -c 'o=x (--legacy-http)'"}, False),
        ("server", {"command_override": "/bin/python s.py --legacy-http</x"}, False),
        ("server", {"command_override": "/bin/python s.py --legacy-http>/x"}, False),
    ],
)
def test_http3_is_what_the_final_run_command_offers(role, fields, http3):
    manager = aioquic(role, **fields)
    manager.initialize_commands()

    assert manager.get_supported_features()["http3"] is http3


def test_http3_is_known_before_the_commands_are_built():
    server = aioquic("server")
    client = aioquic("client", client_legacy_http=False)

    assert server.get_supported_features()["http3"] is False
    assert client.get_supported_features()["http3"] is True


def test_no_feature_without_an_option_is_reported():
    features = aioquic().get_supported_features()

    assert features["asyncio"] is True
    assert not {"websockets", "priority", "push", "datagram"} & set(features)


@pytest.mark.parametrize(
    ("environment_class", "config_class", "sub_type"),
    [
        (
            LocalhostSingleContainerEnvironment,
            LocalhostSingleContainerConfig,
            "localhost_single_container",
        ),
        (ShadowNsEnvironment, ShadowNSConfig, "shadow_ns"),
    ],
    ids=["localhost", "shadow"],
)
def test_http3_outlives_the_run_command_an_environment_resolves(
    tmp_path, environment_class, config_class, sub_type
):
    client = aioquic("client", client_legacy_http=False)
    server = aioquic("server")
    environment = environment_class(
        env_config_to_test=config_class(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type=sub_type,
        event_manager=EventManager(),
    )
    environment.services_managers = [server, client]
    for manager in (server, client):
        manager.run_cmd = environment._resolve_network_placeholders_in_commands(
            manager.finalize_commands(), manager
        )

    assert server.run_cmd["run_cmd"]["command_args"]
    assert server.get_supported_features()["http3"] is False
    assert client.get_supported_features()["http3"] is True


@pytest.mark.parametrize("name", SWITCHES)
def test_a_switch_no_program_reads_is_described_as_not_applied(name):
    assert AioquicConfig.model_fields[name].description.startswith("Not applied")


@pytest.mark.parametrize("role", ["server", "client"])
def test_one_warning_names_each_switch_the_configuration_sets(warnings_of, role):
    manager = aioquic(role, enable_push=False, enable_http3=True)

    assert warnings_of(manager) == [
        f"{role}: the configuration sets enable_http3, enable_push, not applied: "
        "aioquic's example programs have no such option; --legacy-http in the run "
        "command decides HTTP/3 (client_legacy_http for the client)"
    ]


def test_asking_for_the_features_after_the_command_logs_no_second_warning(warnings_of):
    manager = aioquic(enable_push=True)
    manager.initialize_commands()
    warnings = warnings_of(manager)

    manager.get_supported_features()

    assert len(warnings) == 1


def test_the_warning_says_what_decides_http3_only_beside_enable_http3(warnings_of):
    assert warnings_of(aioquic(enable_push=True)) == [
        "server: the configuration sets enable_push, not applied: aioquic's example "
        "programs have no such option"
    ]


def test_a_saved_configuration_names_every_switch(warnings_of):
    saved = AioquicConfig(name="server").model_dump()

    [warning] = warnings_of(manager_of(AioquicConfig(**saved)))

    assert ", ".join(SWITCHES) in warning


@pytest.mark.parametrize("role", ["server", "client"])
def test_a_configuration_that_sets_no_switch_warns_of_none(warnings_of, role):
    assert warnings_of(aioquic(role)) == []


@pytest.mark.parametrize(
    ("certificate", "private_key"),
    [
        ("//opt/certs/cert.pem", "/opt/certs/key.pem"),
        ("/opt/certs/cert.pem", "//opt/certs/key.pem"),
    ],
)
def test_a_default_path_with_two_leading_slashes_is_the_default(
    warnings_of, certificate, private_key
):
    server = aioquic(server_certificate=certificate, server_private_key=private_key)

    assert warnings_of(server) == []
    # The path itself is passed as written.
    arguments = server.generate_run_command()["command_args"]
    assert f"--certificate {certificate} --private-key {private_key}" in arguments


@pytest.mark.parametrize(
    ("folder", "volumes"),
    [
        ("/certs", []),
        ("//certs", []),
        ("/certs/.", []),
        ("/certs", ["/h/ca.pem:/certs/ca.pem"]),
        ("/certs", ["/h/certs:/srv/$D"]),
        ("/certs", ["/h/certs:/certs/cert"]),
    ],
)
def test_the_former_default_pair_warns_when_no_volume_mounts_it(
    warnings_of, folder, volumes
):
    server = aioquic(
        server_certificate=f"{folder}/cert.pem",
        server_private_key=f"{folder}/key.pem",
        volumes=volumes,
    )

    [warning] = warnings_of(server)

    assert "server_certificate" in warning
    assert "server_private_key" in warning
    assert "no volume of the service mounts" in warning


@pytest.mark.parametrize(
    "fields",
    [
        {"volumes": ["/h/certs:/certs:ro"]},
        {"volumes": ["/h/root:/"]},
        {"volumes": ["/h/c.pem:/certs/cert.pem"]},
        {"volumes": ["/h/k.pem:/certs/key.pem"]},
        # Docker Compose expands the variable at deploy, perhaps to the folder.
        {"volumes": ["/h/certs:/$D"]},
        {"volumes": ["/h/certs:/certs/$D"]},
        {"server_certificate": "/srv/certs/cert.pem", "server_private_key": "/srv/k"},
        {"server_certificate": "/certs/server.pem"},
    ],
    ids=[
        "folder-mounted",
        "root-mounted",
        "certificate-mounted",
        "key-mounted",
        "variable-below-root",
        "variable-in-the-folder",
        "another-folder",
        "another-name",
    ],
)
def test_the_former_default_pair_is_silent_when_mounted_or_not_that_pair(
    warnings_of, fields
):
    pair = {
        "server_certificate": "/certs/cert.pem",
        "server_private_key": "/certs/key.pem",
    }

    assert warnings_of(aioquic(**{**pair, **fields})) == []

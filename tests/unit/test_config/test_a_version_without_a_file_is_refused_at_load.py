"""A protocol.version the plugin has no version file for is refused at load.

The service builder looks the version up by name in the version files the
plugin ships for the service's protocol: those of its version_configs folder
and, for a plugin with a folder per protocol, those of the protocol's. A name
that is not there is refused with the names that are, instead of running
another version under it. A plugin that ships no version file refuses nothing.

A value of the wrong type stays refused by the service's config class, also
where a version file would hide it.
"""

from pathlib import Path

import pytest

import panther
from panther.config import ConfigurationManager
from panther.config.core.components.builders import ExperimentBuilder, ServiceBuilder
from panther.config.core.components.validators import validate_config_dict

PICOQUICS = "available versions: draft27-vuln1, draft27-vuln2, draft29, rfc9000"
MINIPS = "available versions: fail, flaky, functional, random, vulnerable"
IVY_TESTER = Path(panther.__file__).parent / "plugins/services/testers/panther_ivy"
BUILDS = pytest.mark.parametrize("build", ["build", "build_with_port_registry"])


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state out of reach, and fill the plugin registries."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")
    ConfigurationManager()


def service(name, version=None, protocol="quic", kind="iut"):
    """Return a server's configuration; a version of None is left out."""
    config = {
        "name": "server",
        "implementation": {"name": name, "type": kind},
        "protocol": {"name": protocol, "role": "server"},
    }
    if version is not None:
        config["protocol"]["version"] = version
    return config


@BUILDS
@pytest.mark.parametrize(
    ("name", "protocol", "version", "offered"),
    [
        ("picoquic", "quic", "rfc9000x", PICOQUICS),
        ("picoquic", "quic", "draft-29", PICOQUICS),
        ("picoquic", "quic", "RFC9000", PICOQUICS),
        ("picoquic", "quic", " ", PICOQUICS),
        ("picoquic", "quic", "../version_configs/rfc9000", PICOQUICS),
        ("ping_pong", "nosuch", "zz", MINIPS),
        ("lsquic", "quic", "draft29", "available versions: rfc9000"),
        ("quant", "quic", "draft29", "available versions: rfc9000"),
        ("aioquic", "quic", "zz", "available versions: rfc9000"),
        ("frr_bgp", "bgp", "rfc9000", "available versions: rfc4271"),
        ("ping_pong", "minip", "nosuch", MINIPS),
    ],
)
def test_a_version_with_no_file_is_refused_with_the_versions_there_are(
    name, protocol, version, offered, build
):
    with pytest.raises(ValueError) as refused:
        getattr(ServiceBuilder(), build)(service(name, version, protocol))

    assert str(refused.value) == (
        f"protocol.version {version!r}: {name} has no version file of that name for "
        f"protocol {protocol}; {offered}"
    )


@BUILDS
@pytest.mark.parametrize("own_version", [None, "rfc9000"])
def test_a_version_under_the_implementations_protocol_is_refused_too(
    own_version, build
):
    # That protocol takes the place of the service's own
    written = service("picoquic", own_version)
    nested = service("picoquic", "rfc9000x")["protocol"]
    written["implementation"]["protocol"] = nested

    with pytest.raises(ValueError, match="^protocol.version 'rfc9000x': picoquic has"):
        getattr(ServiceBuilder(), build)(written)


@BUILDS
def test_the_parameters_that_are_checked_are_those_of_the_protocol_that_runs(build):
    good = {"name": "bgp", "role": "server", "hold_time": 90}
    bad = {**good, "hold_time": "soon"}

    def written(own, nested):
        config = service("frr_bgp", protocol="bgp")
        config["protocol"] = dict(own)
        config["implementation"]["protocol"] = dict(nested)
        return config

    with pytest.raises(ValueError, match="hold_time: 'soon' is not of type"):
        getattr(ServiceBuilder(), build)(written(good, bad))
    config = getattr(ServiceBuilder(), build)(written(bad, good))

    assert config.protocol.hold_time == 90
    assert config.protocol.version == "rfc4271"


def test_the_web_forms_check_reports_the_refusal():
    written = service("picoquic", "rfc9000x")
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

    [error] = result.errors
    assert "service 'srv': protocol.version 'rfc9000x': picoquic" in error.message
    assert PICOQUICS in error.message


def test_the_refusal_names_the_test_and_the_service(tmp_path):
    config = tmp_path / "experiment.yaml"
    config.write_text(
        """\
tests:
  - name: "typo"
    network_environment:
      type: docker_compose
    services:
      quic_server:
        implementation: {name: picoquic, type: iut}
        protocol: {name: quic, role: server, version: rfc9000x}
""",
        encoding="utf-8",
    )

    with pytest.raises(Exception) as refused:
        ConfigurationManager().load_full_config(str(config))

    message = str(refused.value)
    assert "typo" in message
    assert "service 'quic_server': protocol.version 'rfc9000x': picoquic" in message
    assert PICOQUICS in message


@pytest.mark.parametrize("auto_fix", [True, False], ids=["auto-fix", "no-auto-fix"])
def test_no_repair_of_the_builder_hides_the_refusal(auto_fix):
    experiment = {
        "tests": [
            {
                "name": "t",
                "network_environment": {"type": "docker_compose"},
                "services": {"srv": service("picoquic", "rfc9000x")},
            }
        ]
    }

    with pytest.raises(Exception, match="picoquic has no version file of that name"):
        ExperimentBuilder().build(experiment, auto_fix=auto_fix)


@pytest.mark.skipif(
    not (IVY_TESTER / "config_schema.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)
@pytest.mark.parametrize(
    ("protocol", "version", "offered"),
    [
        ("quic", "rfc4271", "available versions: draft29, rfc9000"),
        ("quic", "../bgp/rfc4271", "available versions: draft29, rfc9000"),
        ("QUIC", "rfc4271", "available versions: draft29, rfc9000"),
        ("bgp", "rfc9000", "available versions: rfc4271"),
        ("minip", "rfc9000", MINIPS),
        ("coap", "rfc7252", "it has version files for bgp, minip, quic only"),
    ],
)
def test_a_testers_version_is_looked_up_in_its_protocols_folder(
    protocol, version, offered
):
    written = service("panther_ivy", version, protocol, kind="testers")

    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(written)

    assert str(refused.value) == (
        f"protocol.version {version!r}: panther_ivy has no version file of that name "
        f"for protocol {protocol.lower()}; {offered}"
    )


def test_a_plugin_without_version_files_refuses_no_version():
    config = ServiceBuilder().build(service("nosuch", "anything"))

    assert config.protocol.version == "anything"


@pytest.mark.parametrize("version", [0, False, 5, []], ids=repr)
def test_a_version_that_is_not_text_stays_refused_by_the_config_class(version):
    with pytest.raises(ValueError) as refused:
        ServiceBuilder().build(service("picoquic", version))

    message = " ".join(str(refused.value).split())
    assert "protocol.version Input should be a valid string" in message


@pytest.mark.parametrize("block", ["rfc9000", ["a"], 5], ids=repr)
def test_a_block_that_is_no_mapping_stays_refused_without_a_named_version(block):
    with pytest.raises(ValueError, match="(?s)PicoquicConfig.version"):
        ServiceBuilder().build({**service("picoquic"), "version": block})


@pytest.mark.parametrize("version", [None, "rfc9000"], ids=["unnamed", "named"])
@pytest.mark.parametrize("block", [None, {"server": {"zz": 1}}], ids=["alone", "block"])
@pytest.mark.parametrize("name", ["picoquic", "aioquic"])
def test_a_version_config_that_is_no_mapping_stays_refused(name, block, version):
    written = service(name, version)
    written["implementation"]["version_config"] = "text"
    if block is not None:
        written["version"] = block

    with pytest.raises(ValueError, match="(?s)implementation.version_config"):
        ServiceBuilder().build(written)


def test_a_block_of_the_wrong_type_inside_is_refused_beside_a_named_version():
    written = {**service("picoquic", "rfc9000"), "version": {"server": "text"}}

    with pytest.raises(ValueError, match="(?s)PicoquicConfig.version.server"):
        ServiceBuilder().build(written)


@pytest.mark.parametrize("version", [None, "rfc9000"])
def test_a_version_config_of_the_wrong_type_inside_is_refused_too(version):
    # The typed version it is merged into names the field, under version
    written = service("picoquic", version)
    written["implementation"]["version_config"] = {
        "version": "rfc9000",
        "server": "text",
    }

    with pytest.raises(ValueError, match="(?s)PicoquicConfig.version.server"):
        ServiceBuilder().build(written)

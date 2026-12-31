"""A service volume with a mode Docker Compose does not know is refused at load.

A volume is ``HOST:CONTAINER`` or ``HOST:CONTAINER:MODE``. Docker Compose
ignores a word it does not know, so that a misspelt ``ro`` leaves the mount
writable, and refuses most empty modes and fourth parts only at deploy. Each
is refused when the config loads, by a message that names the volume and the
word. Every mode Docker Compose knows loads as written, several with commas
between them too, and so does a word holding a variable, which Docker Compose
expands at deploy. A volume refused for another reason keeps that reason,
except that a bad mode is named before a volume onto the certificates' path.
"""

import pytest
from click.testing import CliRunner

from panther.config import ConfigurationManager
from panther.config.core.models.service import ServiceConfig

# The modes Docker Compose reads and its three older ones, written out: a word
# missing from the model's list must fail here.
MODES = [
    "ro",
    "rw",
    "z",
    "Z",
    "nocopy",
    "private",
    "rprivate",
    "shared",
    "rshared",
    "slave",
    "rslave",
    "consistent",
    "cached",
    "delegated",
]

PAIR = """tests:
  - name: "volume modes"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
        volumes:
          - "{volume}"
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server
"""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def server_config(**fields):
    """Return a picoquic server's ServiceConfig with the given fields."""
    return ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "role": "server"},
        **fields,
    )


def refusal(*volumes, **fields):
    """Return the message a server with ``volumes`` is refused with."""
    with pytest.raises(ValueError) as caught:
        server_config(volumes=list(volumes), **fields)
    [error] = caught.value.errors()
    return error["msg"].removeprefix("Value error, ")


@pytest.mark.parametrize("mode", MODES)
def test_each_mode_docker_compose_accepts_loads_as_written(mode):
    volume = f"/h:/x:{mode}"

    assert server_config(volumes=[volume]).volumes == [volume]


@pytest.mark.parametrize(
    "volume",
    [
        "/x",
        "/h:/x",
        "./h:/x:ro",
        "~/h:/x:ro",
        "/h:/x:rw,z",
        "/h:/x:ro,Z,rslave",
        "/h:/x:ro,",
        "/h:/x:$MODE",
        "/h:/x:${MODE}",
        "/h:/x:${MODE-ro,z}",
        "/h:/x:ro,$MODE",
        "/h:/x:${MODE-${OTHER},z}",
        "$DATA:/x:ro",
        "${DATA}:/x:ro",
        "/h/$SUB:/x/$SUB:ro",
        # With DRIVE=C these are C:/data mounted onto /x
        "$DRIVE:/data:/x",
        "$DRIVE:/data:/x:ro",
        "${DRIVE}:/data:/x:ro",
        "${DRIVE-${OTHER}}:/data:/x",
        "${DRIVE-$OTHER}:/data:/x",
        # A ':' inside a variable's braces starts no new part
        "${ROOT-${DRIVE}:/data}:/x:ro",
        "/h:/x:${MODE-${KIND}:ro}",
        "$A$B:/data:/x:ro",
        "$DRIVE:/data:$TARGET:ro",
    ],
)
def test_a_volume_docker_compose_accepts_loads_as_written(volume):
    assert server_config(volumes=[volume]).volumes == [volume]


@pytest.mark.parametrize(
    ("volume", "word"),
    [
        ("/h:/x:r0", "r0"),
        ("/h:/x:bogus", "bogus"),
        ("/h:/x:RO", "RO"),
        ("/h:/x: ro", " ro"),
        ("/h:/x:ro ", "ro "),
        ("/h:/x:ro, z", " z"),
        ("/h:/x:z,bogus", "bogus"),
        ("/h:/x:bogus,$MODE", "bogus"),
        ("/h:/x:${MODE-ro,z},bogus", "bogus"),
        ("$DATA:/x:bogus", "bogus"),
        ("${ROOT-${DRIVE}:/data}:/x:bogus", "bogus"),
        ("$DRIVE:/data:/x:bogus", "bogus"),
        ("/h:/x:/y", "/y"),
    ],
)
def test_a_mode_docker_compose_does_not_know_is_refused_by_name(volume, word):
    message = refusal("/h:/first:ro", volume)

    assert f"volume {volume!r} has the mode {word!r}" in message
    assert "write one of " + ", ".join(MODES) + ", or several" in message
    assert "(checked under every network environment)" in message


@pytest.mark.parametrize(
    "volume",
    ["/h:/x:", "/h:/x::ro", "/h:/x:ro:", "/h:/x:,", "$DRIVE:/data:/x:", "$DATA:/x:"],
)
def test_an_empty_mode_or_part_is_refused(volume):
    message = refusal(volume)

    assert f"volume {volume!r} has an empty mode or part" in message
    assert "write HOST:CONTAINER or HOST:CONTAINER:MODE" in message


@pytest.mark.parametrize(
    ("volume", "part"),
    [
        ("/h:/x:ro:extra", "extra"),
        ("/h:/x:ro:z", "z"),
        ("/h:/x:ro:a:b", "b"),
        ("/h:/x:$MODE:ro", "ro"),
        ("$DRIVE:/data:/x:ro:z", "z"),
    ],
)
def test_a_part_after_the_mode_is_refused(volume, part):
    message = refusal(volume)

    assert f"volume {volume!r} has a part too many, {part!r}" in message
    assert "write HOST:CONTAINER or HOST:CONTAINER:MODE" in message


@pytest.mark.parametrize(
    ("volumes", "reason"),
    [
        (["/h:/x:${MODE:-r0}"], "an environment variable with a ':'"),
        (["/h:rel:bogus"], "not an absolute path in the container"),
        (["/h::ro"], "not an absolute path in the container"),
        (["data:/x:bogus"], "names a named volume 'data'"),
        (["C:/data:/x:ro"], "names a named volume 'C'"),
        (["/h:/app/logs:bogus"], "which PANTHER mounts itself"),
        (["/h:/x:bogus", "/h:rel"], "not an absolute path in the container"),
        (["/h:/x:bogus", "/h:/x"], "which an earlier volume"),
    ],
)
def test_a_volume_refused_for_another_reason_keeps_that_reason(volumes, reason):
    assert reason in refusal(*volumes)


def test_the_certificates_check_still_refuses_a_volume_with_a_known_mode():
    message = refusal("/h:/opt/certs:ro", generate_new_certificates=True)

    assert "PANTHER mounts itself" in message


def test_a_bad_mode_is_named_before_a_volume_onto_the_certificates_path():
    message = refusal("/h:/opt/certs:ro", "/a:/x:bogus", generate_new_certificates=True)

    assert "volume '/a:/x:bogus' has the mode 'bogus'" in message


def test_a_refused_assignment_keeps_the_old_volumes():
    config = server_config(volumes=["/h:/x:ro"])

    with pytest.raises(ValueError, match="has the mode 'r0'"):
        config.volumes = ["/h:/x:r0"]

    assert config.volumes == ["/h:/x:ro"]


def test_the_fields_description_names_every_mode():
    description = ServiceConfig.model_json_schema()["properties"]["volumes"][
        "description"
    ]

    listed = description.partition("MODE is one of ")[2].partition(", or several")[0]
    assert listed.replace(" and ", ", ").split(", ") == MODES


REFUSED = [
    pytest.param("/h:/x:r0", "has the mode 'r0'", id="unknown mode"),
    pytest.param("/h:/x:", "has an empty mode or part", id="empty mode"),
    pytest.param("/h:/x:ro:extra", "has a part too many, 'extra'", id="fourth part"),
]


@pytest.mark.parametrize(("volume", "reason"), REFUSED)
def test_the_loader_a_run_uses_refuses_the_file(tmp_path, volume, reason):
    config = tmp_path / "pair.yaml"
    config.write_text(PAIR.format(volume=volume))

    with pytest.raises(ValueError) as caught:
        ConfigurationManager(
            experiment_file=str(config)
        ).load_and_validate_experiment_config()

    assert "volumes" in str(caught.value)
    assert f"volume {volume!r} {reason}" in str(caught.value)


@pytest.mark.parametrize(("volume", "reason"), REFUSED)
def test_config_validate_refuses_the_file(tmp_path, volume, reason):
    # Imported here, so the rest of the file still runs if the CLI cannot load.
    from panther.cli.core.main import cli

    config = tmp_path / "pair.yaml"
    config.write_text(PAIR.format(volume=volume))

    result = CliRunner().invoke(cli, ["config", "validate", "--config", str(config)])

    assert result.exit_code != 0
    assert "volumes" in result.output
    assert f"volume {volume!r} {reason}" in result.output

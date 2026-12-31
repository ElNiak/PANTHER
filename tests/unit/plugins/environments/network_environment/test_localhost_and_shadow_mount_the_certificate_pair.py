"""Localhost and Shadow give PANTHER's certificate pair to a service that reads it.

A service whose run command names /opt/certs, or that sets
generate_new_certificates, finds cert.pem and key.pem in the folder its command
reads once PANTHER has moved the command's paths. Each test starts the whole
environment on the stand-in Docker, reads that folder out of the rendered file
and looks for it among the mounts of the container that was started.
"""

import re
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import panther
from panther.plugins.environments.network_environment.localhost_single_container import (
    localhost_single_container,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.shadow_ns import shadow_ns
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)

LOCALHOST, SHADOW = "localhost_single_container", "shadow_ns"
CLASSES = {
    LOCALHOST: (
        localhost_single_container,
        localhost_single_container.LocalhostSingleContainerEnvironment,
        LocalhostSingleContainerConfig,
    ),
    SHADOW: (shadow_ns, shadow_ns.ShadowNsEnvironment, ShadowNSConfig),
}
# The picoquic each environment's shipped tests run
PICOQUIC = {LOCALHOST: "picoquic", SHADOW: "picoquic_shadow"}
PAIR_FILES = ["cert.pem", "key.pem"]
IVY_PLUGIN = (
    Path(panther.__file__).parent
    / "plugins/services/testers/panther_ivy/panther_ivy.py"
)
needs_ivy = pytest.mark.skipif(
    not IVY_PLUGIN.is_file(), reason="the panther_ivy submodule is not checked out"
)
under_each_environment = pytest.mark.parametrize("environment", [LOCALHOST, SHADOW])


def service(name, plugin, role="server", **fields):
    """Return one service's YAML.

    Args:
        name: The service's name.
        plugin: Its implementation; panther_ivy is a tester, with a test.
        role: Its role; every role but server targets the_server.
        **fields: The service's other fields, each value as YAML text.
    """
    tester = plugin == "panther_ivy"
    lines = [
        f"      {name}:",
        "        timeout: 60",
        "        implementation:",
        f"          name: {plugin}",
        f"          type: {'testers' if tester else 'iut'}",
        *(["          test: quic_server_test_stream"] if tester else []),
        "        protocol:",
        "          name: quic",
        "          version: rfc9000",
        f"          role: {role}",
        *([] if role == "server" else ["          target: the_server"]),
        "        ports: []",
        *(f"        {field}: {value}" for field, value in fields.items()),
    ]
    return "\n".join(lines) + "\n"


class Started:
    """One test's environment on the stand-in Docker.

    Attributes:
        out: The test's output folder.
        daemon: The stand-in Docker.
        managers: The service managers, by their names.
        warnings: What the environment logged as WARNING.
    """

    def __init__(self, stand_in, tmp_path, environment, services):
        """Load the test and make its environment, not set up yet."""
        module, environment_class, config_class = CLASSES[environment]
        loaded = stand_in.load_test(tmp_path, environment, services)
        env = environment_class(
            config_class(**loaded.test.network_environment.model_dump()),
            str(loaded.out),
            "network_environment",
            environment,
            loaded.events,
        )
        env.initialize(
            loaded.test, str(loaded.out), loaded.events, loaded.setup["global_config"]
        )
        env.env_config_to_test.enable_background_monitoring = False
        self.daemon = (
            stand_in.LocalhostDocker()
            if environment == LOCALHOST
            else stand_in.Docker()
        )
        self.daemon.images.update(stand_in.service_images(loaded))
        self.environment, self.env, self.out = environment, env, loaded.out
        self.managers, self.setup = loaded.managers, loaded.setup
        self.names = list(loaded.managers)
        self.warnings = []
        self._standing_in = lambda: stand_in.standing_in(self.daemon, module)

    def set_up(self):
        """Set the environment up, as a test case does."""
        with (
            self._standing_in(),
            patch.object(self.env.logger, "warning", self.warnings.append),
        ):
            assert self.env.setup_environment(**self.setup)

    def launch(self):
        """Start the container."""
        with self._standing_in():
            self.env.launch_environment_services()

    def mounts(self):
        """Return the container paths of the pair's folder, one for each mount.

        They come from the words of the ``docker run``, so a folder that is
        mounted twice is there twice.
        """
        [words] = [words for words in self.daemon.commands if words[1] == "run"]
        volumes = [words[i + 1] for i, word in enumerate(words) if word == "-v"]
        host = f"{self.out.absolute()}/certs:"
        return [
            volume.removeprefix(host) for volume in volumes if volume.startswith(host)
        ]

    def folders_read(self):
        """Return the folders each service's rendered command reads a pair in."""
        if self.environment == LOCALHOST:
            script = (self.out / "run.sh").read_text()
            commands = {
                name: re.search(
                    rf'^log "Starting {name}\.\.\."$.*?^ *(timeout .*?)$',
                    script,
                    re.M | re.S,
                )[1]
                for name in self.names
            }
        else:
            hosts = yaml.safe_load((self.out / "shadow.yml").read_text())["hosts"]
            commands = {
                name: hosts[re.sub("[-_]", ".", name)]["processes"][0]["args"]
                for name in self.names
            }
        return {
            name: set(re.findall(r"(/[^\s\"',:=]*)/(?:cert|key)\.pem", command))
            for name, command in commands.items()
        }

    def files(self):
        """Return the names in the pair's folder, None when there is none."""
        folder = self.out / "certs"
        if not folder.exists():
            return None
        return sorted(path.name for path in folder.iterdir())


def start(stand_in, tmp_path, environment, services):
    """Set a test's environment up and start its container."""
    started = Started(stand_in, tmp_path, environment, services)
    started.set_up()
    started.launch()
    return started


@pytest.mark.parametrize(
    ("environment", "readers"),
    [
        pytest.param(LOCALHOST, ["the_server"], id=LOCALHOST),
        # picoquic_shadow's client names the pair too
        pytest.param(SHADOW, ["the_server", "the-client"], id=SHADOW),
    ],
)
def test_a_service_finds_the_pair_where_its_command_reads_it(
    stand_in, tmp_path, environment, readers
):
    """Without the setting, and without the pair's key in the image."""
    plugin = PICOQUIC[environment]
    services = service("the_server", plugin) + service("the-client", plugin, "client")

    started = start(stand_in, tmp_path, environment, services)

    read = started.folders_read()
    assert [name for name in started.names if read[name]] == readers
    folders = [folder for name in readers for folder in read[name]]
    assert started.mounts() == folders
    assert len(set(folders)) == len(readers)
    assert started.files() == PAIR_FILES
    for dockerfile in started.daemon.dockerfiles.values():
        assert not re.search(r"^(COPY|ADD) .*certs", dockerfile, re.M)
    assert not [line for line in started.warnings if "certificate" in line]


@under_each_environment
def test_a_service_that_reads_no_pair_is_given_none(stand_in, tmp_path, environment):
    """quic_go's server names the pair its own image holds in another folder."""
    services = service("the_server", "quic_go", volumes='["/h/certs:/opt/certs"]')

    started = start(stand_in, tmp_path, environment, services)

    assert started.mounts() == []
    assert started.files() is None
    assert not [line for line in started.warnings if "certificate" in line]


@under_each_environment
def test_the_setting_gives_the_pair_whatever_the_command_names(
    stand_in, tmp_path, environment
):
    """Under the setting quic_go's server names the pair, and mvfst's does not."""
    setting = {"generate_new_certificates": "true"}
    services = service("the_server", "quic_go", **setting)
    services += service("other", "mvfst", **setting)

    started = start(stand_in, tmp_path, environment, services)

    read = started.folders_read()
    assert read["other"] == set()
    assert started.mounts() == [*read["the_server"], "/opt/other/certs"]
    assert started.files() == PAIR_FILES


@under_each_environment
@pytest.mark.parametrize(
    "volumes",
    [
        ["/h/certs:/opt/certs:ro"],
        ["/h/c.pem:/opt/certs/cert.pem", "/h/k.pem:/opt/certs/key.pem"],
        ["/h/opt:/opt"],
        ["/h/certs:/opt/$D"],
    ],
    ids=["folder", "both-files", "parent", "variable"],
)
def test_a_volume_on_the_folder_is_named_and_the_pair_is_mounted(
    stand_in, tmp_path, environment, volumes
):
    """No volume is mounted under these environments, so none withholds the pair.

    A service that is not given the pair loses nothing to it: no warning names one.
    """
    written = str([*volumes, "/h/data:/data"]).replace("'", '"')
    services = service("the_server", PICOQUIC[environment], volumes=written)
    services += service("other", "quic_go", volumes='["/h/other:/opt/certs"]')

    started = start(stand_in, tmp_path, environment, services)

    assert started.mounts() == [*started.folders_read()["the_server"]]
    assert started.files() == PAIR_FILES
    [warning] = [line for line in started.warnings if "certificate" in line]
    for named in ("the_server", environment, *volumes):
        assert named in warning
    assert "/h/data" not in warning


@under_each_environment
def test_the_setting_beside_a_volume_on_a_file_of_the_folder_warns_too(
    stand_in, tmp_path, environment
):
    """The configuration refuses only a volume on the folder itself."""
    volume = "/h/c.pem:/opt/certs/cert.pem"
    services = service(
        "the_server",
        "mvfst",
        volumes=f'["{volume}"]',
        generate_new_certificates="true",
    )

    started = start(stand_in, tmp_path, environment, services)

    assert started.mounts() == ["/opt/the_server/certs"]
    assert len([line for line in started.warnings if volume in line]) == 1


@under_each_environment
def test_a_volume_a_manager_holds_as_a_mapping_is_named_too(
    stand_in, tmp_path, environment
):
    """A manager may add a volume of its own in that form."""
    services = service("the_server", PICOQUIC[environment])
    started = Started(stand_in, tmp_path, environment, services)
    volume = {"local": "/h/certs", "container": "/opt/certs:ro"}
    started.managers["the_server"].volumes = [volume]

    started.set_up()
    started.launch()

    assert started.mounts() == [*started.folders_read()["the_server"]]
    [warning] = [line for line in started.warnings if "certificate" in line]
    assert "/h/certs" in warning


@needs_ivy
@under_each_environment
def test_two_formal_testers_share_one_mount(stand_in, tmp_path, environment):
    """Their paths are not moved, so both read the pair in /opt/certs itself."""
    setting = {"generate_new_certificates": "true"}
    services = service("the_server", PICOQUIC[environment])
    services += service("ivy_one", "panther_ivy", "client", **setting)
    services += service("ivy_two", "panther_ivy", "client", **setting)

    started = start(stand_in, tmp_path, environment, services)

    assert started.mounts() == [*started.folders_read()["the_server"], "/opt/certs"]
    # The mounts a tester adds for itself cover nothing
    assert not [line for line in started.warnings if "certificate" in line]


@needs_ivy
@under_each_environment
@pytest.mark.parametrize(
    ("formal", "folder"),
    [(True, "/opt/certs"), (False, "/opt/ivy_one/certs")],
    ids=["formal", "not-formal"],
)
def test_a_tester_reads_the_pair_where_it_is_mounted(
    stand_in, tmp_path, environment, formal, folder
):
    """Only a formal verification tester keeps its paths; another's are moved."""
    services = service("the_server", "mvfst")
    services += service("ivy_one", "panther_ivy", "client")
    started = Started(stand_in, tmp_path, environment, services)
    tester = started.managers["ivy_one"]
    assert tester.is_tester()
    tester.is_formal_verification_tester = lambda: formal
    tester.run_cmd["run_cmd"]["command_args"] += " cert=/opt/certs/cert.pem"

    started.set_up()
    started.launch()

    assert started.folders_read()["ivy_one"] == {folder}
    assert started.mounts() == [folder]


@under_each_environment
def test_a_second_set_up_mounts_the_pair_once(stand_in, tmp_path, environment):
    """The commands the first one rewrote still name the folder.

    The pair of the first one is kept: a running container may read it.
    """
    services = service("the_server", PICOQUIC[environment])
    started = Started(stand_in, tmp_path, environment, services)

    started.set_up()
    for name in PAIR_FILES:
        (started.out / "certs" / name).write_text(f"this test's {name}")
    started.set_up()
    started.launch()

    assert started.mounts() == [*started.folders_read()["the_server"]]
    for name in PAIR_FILES:
        assert (started.out / "certs" / name).read_text() == f"this test's {name}"


@under_each_environment
@pytest.mark.parametrize("there", PAIR_FILES)
def test_half_a_pair_gives_way_to_a_new_one(stand_in, tmp_path, environment, there):
    """A key and a certificate that do not belong together serve no one."""
    services = service("the_server", PICOQUIC[environment])
    started = Started(stand_in, tmp_path, environment, services)
    folder = started.out / "certs"
    folder.mkdir()
    (folder / there).write_text("half a pair")

    started.set_up()

    texts = {path.name: path.read_text() for path in folder.iterdir()}
    # What the stand-in openssl writes in each file it makes
    assert texts == dict.fromkeys(PAIR_FILES, "made\n")


@under_each_environment
@pytest.mark.parametrize("missing", [False, True], ids=["failing", "missing"])
def test_without_a_working_openssl_the_set_up_ends_before_an_image_is_built(
    stand_in, tmp_path, monkeypatch, environment, missing
):
    """The run does not go on to a server that finds no certificate."""
    stand_in.openssl.write_text("#!/bin/sh\necho no such option >&2\nexit 1\n")
    services = service("the_server", PICOQUIC[environment])
    started = Started(stand_in, tmp_path, environment, services)
    if missing:
        monkeypatch.setenv("PATH", str(tmp_path / "no-programs"))
    said = "No such file.*openssl" if missing else "no such option"

    with pytest.raises(RuntimeError, match=f"ertificate generation.*{said}"):
        started.set_up()

    assert started.daemon.built == []


@under_each_environment
def test_a_file_where_the_folder_goes_ends_the_set_up_with_its_own_error(
    stand_in, tmp_path, environment
):
    """The folder is made before openssl runs, so the error is the file system's."""
    services = service("the_server", PICOQUIC[environment])
    started = Started(stand_in, tmp_path, environment, services)
    (started.out / "certs").write_text("")

    with pytest.raises(FileExistsError, match="certs"):
        started.set_up()

    assert started.daemon.built == []

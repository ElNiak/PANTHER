"""PANTHER collects the capture that holds a service's packets, and names an empty one.

A service's pre-run commands start tshark. They are the ones of a real Docker Compose
test and run here in bash, on a stand-in tshark, with the container's log folder moved
to the service's folder in the test's output, where Docker Compose mounts it. Then the
environment collects the outputs.
"""

import os
import struct
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

SERVICE = """      {name}:
        timeout: 60
        implementation:
          name: {plugin}
          type: iut
        protocol:
          name: {protocol}
          role: {role}
        ports: []
"""
PROTOCOLS = {"ping_pong": "minip", "frr_bgp": "bgp"}
CLIENT = "client\n          target: server"


def block(kind, body, order="<"):
    """Return a pcapng block: its kind, its length, its body, its length again."""
    length = struct.pack(f"{order}I", len(body) + 12)
    return struct.pack(f"{order}I", kind) + length + body + length


def capture_of(*packets, order="<"):
    """Return what tshark writes: a section, an interface, each packet, counts."""
    section = struct.pack(f"{order}IHHq", 0x1A2B3C4D, 1, 0, -1)
    return b"".join(
        [
            block(0x0A0D0D0A, section, order),
            block(1, struct.pack(f"{order}HHI", 1, 0, 0), order),
            *(
                block(6, struct.pack(f"{order}5I", 0, 0, 0, 4, 4) + packet, order)
                for packet in packets
            ),
            block(5, bytes(12), order),
        ]
    )


PACKETS = capture_of(b"ping", b"pong")
OLDER_FORMAT = ("a1b2c3d4", "d4c3b2a1", "a1b23c4d", "4d3cb2a1")
REFUSED = "tshark: Couldn't run /usr/bin/dumpcap in child process: Not permitted"
# The fourth word is the interface and the last one the file
RECORDS = """#!/bin/bash
echo "Capturing on '$4'" >&2
cp "$HOME/packets" "${@: -1}"
"""
CANNOT_START = f"""#!/bin/bash
echo "Capturing on '$4'" >&2
echo "{REFUSED}" >&2
echo "0 packets captured" >&2
exit 2
"""
RECORDS_NOTHING = """#!/bin/bash
echo 'Running as user "root" and group "root". This could be dangerous.' >&2
echo "Capturing on '$4'" >&2
FIRST
echo "tshark: cap_set_proc() fail return: Operation not permitted" >&2
echo >&2
echo "tshark: cap_set_proc() fail return: Operation not permitted" >&2
echo >&2
"""


class PreparedTest:
    """A Docker Compose test of a pair, whose containers are not started.

    Attributes:
        env: The environment, once it has prepared the services.
        managers: The service managers, by their names.
        logs: The folder that holds the services' log folders.
        warnings: What the environment logs as WARNING.
        collected: What it logs as INFO while it collects.
    """

    def __init__(self, stand_in, tmp_path, pattern, plugin="picoquic"):
        """Prepare the test's services.

        Args:
            stand_in: The fixture that stands in for Docker.
            tmp_path: The folder the test's files are written in.
            pattern: Where each service's output patterns look for its capture;
                None for a service that has no such pattern, "its own" for the
                plugin's.
            plugin: The plugin of both programs.
        """
        self.home = tmp_path
        pair = "".join(
            SERVICE.format(
                name=name,
                role=role,
                plugin=plugin,
                protocol=PROTOCOLS.get(plugin, "quic"),
            )
            for name, role in (("server", "server"), ("client", CLIENT))
        )

        def prepare(managers):
            if pattern == "its own":
                return
            for manager in managers.values():
                patterns = [x for x in manager.get_output_patterns() if x[0] != "pcap"]
                if pattern:
                    patterns.append(("pcap", pattern))
                manager.get_output_patterns = lambda patterns=patterns: patterns

        loaded = stand_in.load_test(
            tmp_path, "docker_compose", pair, False, prepare=prepare
        )
        self.managers, self.logs = loaded.managers, loaded.out / "logs"
        self.warnings, self.collected = [], []
        self.env = env = DockerComposeEnvironment(
            DockerComposeConfig(),
            str(loaded.out),
            "network_environment",
            "docker_compose",
            loaded.events,
        )
        env.initialize(
            loaded.test, loaded.out, loaded.events, loaded.setup["global_config"]
        )
        env.services_managers = list(self.managers.values())
        with (
            patch.object(env.port_manager, "check_port_availability"),
            patch.object(env.output_manager, "check_disk_space"),
        ):
            env.prepare_environment()

    def record(self, tmp_path, tshark):
        """Run each service's commands on a tshark with this text, None for none."""
        programs = tmp_path / "programs"
        programs.mkdir()
        (self.home / "packets").write_bytes(PACKETS)
        for name in ("bash", "cp", "touch"):
            places = [Path("/usr/bin", name), Path("/bin", name)]
            (programs / name).symlink_to(next(x for x in places if x.exists()))
        if tshark:
            (programs / "tshark").write_text(tshark)
            (programs / "tshark").chmod(0o755)
        for name, manager in self.managers.items():
            logs = self.logs / name
            (logs / "artifacts").mkdir(parents=True, exist_ok=True)
            commands = [
                command
                for command in map(str, manager.run_cmd["pre_run_cmds"])
                if "packet_capture.log" in command or ".pcap" in command
            ]
            # tshark holds the pipes until it ends, so its file is written by then
            subprocess.run(
                [
                    "/bin/bash",
                    "-c",
                    "\n".join(commands).replace("/app/logs", str(logs)),
                ],
                env={"PATH": str(programs), "HOME": str(self.home)},
                check=True,
                capture_output=True,
                timeout=30,
            )

    def collect(self):
        """Register and collect the outputs, and return them by their keys."""
        self.env.output_files.clear()
        logger = self.env.logger
        with (
            patch.object(logger, "warning", self._keep_in(self.warnings)),
            patch.object(logger, "info", self._keep_in(self.collected)),
        ):
            self.env.register_service_outputs(
                self.env.services_managers, lambda name: self.logs / name
            )
            return self.env.collect_outputs()

    @staticmethod
    def _keep_in(texts):
        """Return a logger's method that keeps each line's text."""
        return lambda text, *values: texts.append(text % values if values else text)


@pytest.mark.parametrize(
    ("pattern", "place", "plugin"),
    [
        ("artifacts/{service_name}.pcap", "artifacts/{name}.pcap", "picoquic"),
        ("{service_name}.pcap", "{name}.pcap", "picoquic"),
        # Its image is Alpine's, with a tshark of its own
        ("its own", "artifacts/{name}.pcap", "quant"),
        ("its own", "{name}.pcap", "ping_pong"),
        ("artifacts/of {service_name}.pcap", "artifacts/of {name}.pcap", "picoquic"),
    ],
)
def test_the_collected_capture_is_the_one_with_the_packets(
    stand_in, tmp_path, pattern, place, plugin
):
    """One file is written, where the service's own pattern says."""
    test = PreparedTest(stand_in, tmp_path, pattern, plugin)

    test.record(tmp_path, RECORDS)
    outputs = test.collect()

    for name in ("server", "client"):
        capture = Path(outputs[f"pcap_{name}"])
        assert capture == test.logs / name / place.format(name=name)
        assert capture.read_bytes() == PACKETS
        assert list((test.logs / name).rglob("*.pcap")) == [capture]
        said = (test.logs / name / "packet_capture.log").read_text()
        assert said.startswith(f"Starting packet capture for {name}...\n")
        assert "Capturing on 'any'\n" in said
    assert test.warnings == []


def test_a_service_without_such_a_pattern_is_recorded_in_its_log_folder(
    stand_in, tmp_path
):
    """A tester's further patterns look for it there."""
    test = PreparedTest(stand_in, tmp_path, None)

    test.record(tmp_path, RECORDS)

    assert (test.logs / "server/server.pcap").read_bytes() == PACKETS


@pytest.mark.parametrize(
    ("pattern", "place", "plugin"),
    [
        ("{service_name}.pcap", "{name}.pcap", "picoquic"),
        ("artifacts/of {service_name}.pcap", "artifacts/of {name}.pcap", "picoquic"),
        ("its own", "{name}.pcap", "ping_pong"),
        # Its patterns name no capture, which is recorded all the same
        ("its own", "{name}.pcap", "frr_bgp"),
    ],
)
def test_each_empty_capture_is_one_warning_with_tsharks_reason(
    stand_in, tmp_path, pattern, place, plugin
):
    """Outputs are collected more than once in a test."""
    test = PreparedTest(stand_in, tmp_path, pattern, plugin)

    test.record(tmp_path, CANNOT_START)
    test.collect()
    test.collect()

    assert test.warnings == [
        f"No packets of {name} were recorded: "
        f"{test.logs / name / place.format(name=name)} holds none ({REFUSED})"
        for name in ("server", "client")
    ]
    assert not [x for x in test.collected if ".pcap" in x], "none is said to be found"


@pytest.mark.parametrize(
    ("content", "warned"),
    [
        (b"", True),
        (capture_of(), True),
        (capture_of(order=">"), True),
        (capture_of(b"ping"), False),
        (capture_of(b"ping", order=">"), False),
        (b"another format", False),
        (PACKETS[:40], True),
        (capture_of() + block(2, bytes(24)), False),
        (capture_of() + block(3, bytes(8)), False),
        # A damaged block says that it has no length
        (capture_of() + bytes(12), False),
        (capture_of() + block(5, b"") * 6000, False),
        *((bytes.fromhex(magic) + bytes(20), True) for magic in OLDER_FORMAT),
        *((bytes.fromhex(magic) + bytes(40), False) for magic in OLDER_FORMAT),
    ],
    ids=[
        "empty",
        "header",
        "big-endian-header",
        "packet",
        "big-endian",
        "other",
        "cut",
        "older-packet-block",
        "simple-packet-block",
        "no-length",
        "many-blocks",
        *(f"older-format-header-{magic}" for magic in OLDER_FORMAT),
        *(f"older-format-packet-{magic}" for magic in OLDER_FORMAT),
    ],
)
def test_a_capture_with_a_header_and_no_packet_counts_as_empty(
    stand_in, tmp_path, content, warned
):
    """The recording ran and saw nothing. The file stays an output."""
    test = PreparedTest(stand_in, tmp_path, "{service_name}.pcap")
    test.record(tmp_path, RECORDS)
    capture = test.logs / "server/server.pcap"
    capture.write_bytes(content)

    outputs = test.collect()

    assert Path(outputs["pcap_server"]) == capture
    assert len(test.warnings) == warned
    assert all("No packets of server" in text for text in test.warnings)


def test_a_capture_that_the_user_may_not_read_is_collected(stand_in, tmp_path):
    """On Linux a container's root can write such a file."""
    test = PreparedTest(stand_in, tmp_path, "{service_name}.pcap")
    test.record(tmp_path, RECORDS)
    capture = test.logs / "server/server.pcap"
    capture.chmod(0)

    outputs = test.collect()

    assert str(capture) in map(str, outputs.values())
    assert test.warnings == []


@pytest.mark.parametrize("linked", [False, True], ids=["folder", "link"])
def test_a_capture_in_a_folder_the_user_may_not_search_is_passed_over(
    stand_in, tmp_path, linked
):
    """The other outputs are still collected."""
    test = PreparedTest(stand_in, tmp_path, "artifacts/{service_name}.pcap")
    test.record(tmp_path, RECORDS)
    # The outputs are registered while the folder is open
    test.collect()
    folder = test.logs / "server/artifacts"
    if linked:
        folder = tmp_path / "closed"
        folder.mkdir()
        capture = test.logs / "server/artifacts/server.pcap"
        capture.unlink()
        capture.symlink_to(folder / "server.pcap")
    folder.chmod(0)

    try:
        outputs = test.env.collect_outputs()
    finally:
        folder.chmod(0o700)

    assert "pcap_client" in outputs
    assert "pcap_server" not in outputs


def test_a_capture_that_vanishes_does_not_end_the_collection(
    stand_in, tmp_path, monkeypatch
):
    """The other outputs are still collected."""
    test = PreparedTest(stand_in, tmp_path, "{service_name}.pcap")
    test.record(tmp_path, RECORDS)
    monkeypatch.setattr(os.path, "getsize", Mock(side_effect=FileNotFoundError))

    outputs = test.collect()

    assert "pcap_client" in outputs
    assert test.warnings == []


def test_the_last_error_of_tshark_is_the_reason(stand_in, tmp_path):
    """The first one can be a remark on the user who runs it."""
    test = PreparedTest(stand_in, tmp_path, "{service_name}.pcap")

    test.record(
        tmp_path, CANNOT_START.replace("Capturing on", "tshark: a remark; Capturing on")
    )
    test.collect()

    assert len(test.warnings) == 2
    assert all(x.endswith(f"({REFUSED})") for x in test.warnings)


@pytest.mark.parametrize(
    ("first", "reason"),
    [("", "{log} names no error of tshark"), (f'echo "{REFUSED}" >&2', REFUSED)],
    ids=["alone", "after-an-error"],
)
def test_a_line_that_a_good_recording_has_too_is_no_reason(
    stand_in, tmp_path, first, reason
):
    """The text is that of a Localhost container whose tshark recorded."""
    test = PreparedTest(stand_in, tmp_path, "{service_name}.pcap")

    test.record(tmp_path, RECORDS_NOTHING.replace("FIRST", first))
    test.collect()

    assert test.warnings == [
        f"No packets of {name} were recorded: {test.logs}/{name}/{name}.pcap holds none "
        f"({reason.format(log=test.logs / name / 'packet_capture.log')})"
        for name in ("server", "client")
    ]


@pytest.mark.parametrize("held", [False, True], ids=["no-writer", "a-writer"])
def test_a_pipe_in_the_logs_place_is_not_waited_for(stand_in, tmp_path, held):
    """The container can put one there, and a process can hold it open."""
    test = PreparedTest(stand_in, tmp_path, "{service_name}.pcap")
    test.record(tmp_path, CANNOT_START)
    log = test.logs / "server/packet_capture.log"
    log.unlink()
    os.mkfifo(log)
    writer = os.open(log, os.O_RDWR) if held else None

    try:
        test.collect()
    finally:
        if held:
            os.close(writer)

    assert test.warnings[0].endswith(f"({log} names no error of tshark)")


def test_an_image_without_tshark_is_the_reason(stand_in, tmp_path):
    """The shell says so, in the place of tshark."""
    test = PreparedTest(stand_in, tmp_path, "{service_name}.pcap")

    test.record(tmp_path, None)
    test.collect()

    assert len(test.warnings) == 2
    assert all(x.endswith("tshark: command not found)") for x in test.warnings)


def test_a_reason_is_not_read_through_a_link(stand_in, tmp_path):
    """The container can put a link in the log's place."""
    test = PreparedTest(stand_in, tmp_path, "{service_name}.pcap")
    test.record(tmp_path, RECORDS)
    capture = test.logs / "server/server.pcap"
    capture.write_text("")
    (tmp_path / "elsewhere").write_text("tshark: a line of another file\n")
    log = test.logs / "server/packet_capture.log"
    log.unlink()
    log.symlink_to(tmp_path / "elsewhere")

    test.collect()

    assert test.warnings == [
        f"No packets of server were recorded: {capture} holds none "
        f"({log} names no error of tshark)"
    ]

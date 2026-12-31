"""A Compose test's teardown gives the files its containers wrote to the user.

On native Linux a container's files under the run's mounted folders, ``logs/``
and ``ticket/``, belong to root, so the user who ran PANTHER cannot copy,
replace or delete some of them. Once ``docker compose down`` has run, or has
failed, and before the sweep that removes images, a short container of the
run's own image gives every entry of both folders to the owner of ``logs/``,
which PANTHER made. It runs only when an entry belongs to another user. A
hand-back that fails is one WARNING: it neither raises nor counts as a failed
teardown.

Docker is replaced: the Compose commands go to a stand-in executor and the
hand-back's own ``docker run`` to a stand-in ``subprocess.run``. The owners are
replaced too, through ``os.getuid`` and ``os.lstat``.
"""

import errno
import logging
import os
import subprocess
from pathlib import Path

import pytest

from panther.core.exceptions.fast_fail import DockerComposeException
from panther.core.reporting.status_collector import StatusCollector, TestStatus
from panther.plugins.environments.network_environment.docker_compose.docker_compose_lifecycle_manager import (
    DockerComposeLifecycleManager,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
)

HOST_USER = 1000
CONTAINER_ROOT = 0
COMPOSE_FILE = """\
services:
  server:
    image: picoquic-rfc9000:latest
    platform: linux/amd64
  client:
    image: aioquic-rfc9000:latest
    platform: linux/amd64
"""
#: A shell command that prints a byte that is not UTF-8, as docker might
ODD_BYTE = "printf 'Error: caf\\351 is busy\\n' >&2"


class Records(logging.Handler):
    """Keep every record's level name and text."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))

    @property
    def warnings(self):
        """The text of each record at WARNING or above."""
        return [text for level, text in self.lines if level not in ("DEBUG", "INFO")]


class Teardown:
    """A lifecycle manager whose docker commands and file owners are stand-ins."""

    def __init__(self, tmp_path, monkeypatch):
        self.output_dir = tmp_path / "0_handshake"
        self.logs = self.output_dir / "logs"
        self.ticket = self.output_dir / "ticket"
        (self.logs / "server").mkdir(parents=True)
        (self.logs / "server" / "stdout.log").write_text("hello")
        compose_file = self.output_dir / "docker_compose.yml"
        compose_file.write_text(COMPOSE_FILE)

        #: Every docker command, in order; "sweep" for the sweep by label
        self.commands = []
        #: The paths that are not the host user's, with their owners
        self.owners = {}
        self.host_user = HOST_USER
        self.down_error = None
        #: What the hand-back's ``docker run`` returns, the error it raises, or
        #: a shell command run in its place, for its output to be decoded
        self.answer = subprocess.CompletedProcess([], 0, "", "")
        #: The same for ``docker rm``
        self.removal = subprocess.CompletedProcess([], 0, "", "")
        #: Whether an answer of 0 gives the files to the host user
        self.gives_back = True

        self.records = Records()
        logger = logging.Logger("hand-back", logging.DEBUG)
        logger.addHandler(self.records)
        self.manager = DockerComposeLifecycleManager(
            services_managers=[],
            network_name="0-handshake",
            config_file_path=compose_file,
            output_dir=self.output_dir,
            timeout=300,
            docker_executor=self,
            logger=logger,
        )

        real_lstat = os.lstat
        self.real_run = subprocess.run

        def lstat(path, **kwargs):
            read = real_lstat(path, **kwargs)
            if not Path(path).is_relative_to(self.output_dir):
                return read
            fields = list(read)
            fields[4] = self.owners.get(Path(path), HOST_USER)
            return os.stat_result(fields)

        def sweep(**_kwargs):
            self.commands.append("sweep")

        monkeypatch.setattr(os, "lstat", lstat)
        monkeypatch.setattr(os, "getuid", lambda: self.host_user)
        monkeypatch.setattr(subprocess, "run", self.run)
        monkeypatch.setattr(NetworkEnvironmentUtils, "cleanup_docker_resources", sweep)

    def execute_docker_command(self, docker_args, **_kwargs):
        """Stand in for the environment's Compose commands."""
        self.commands.append(docker_args)
        if "down" in docker_args and self.down_error:
            raise self.down_error
        return subprocess.CompletedProcess(docker_args, 0, "", "")

    def run(self, command, **kwargs):
        """Stand in for the hand-back's own docker commands."""
        self.commands.append(command)
        self.limit = kwargs["timeout"]
        answer = self.answer if command[1] == "run" else self.removal
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            answer = self.real_run(["/bin/bash", "-c", answer], **kwargs)
        if command[1] == "run" and answer.returncode == 0 and self.gives_back:
            self.owners.clear()
        return answer

    @property
    def order(self):
        """Each command's own word: kill, down, run, rm or sweep."""
        words = ("kill", "down", "run", "rm", "sweep")
        return [
            next(word for word in words if word == command or word in command)
            for command in self.commands
        ]


@pytest.fixture
def teardown(tmp_path, monkeypatch):
    """A test's teardown in which the server container wrote one log as root."""
    made = Teardown(tmp_path, monkeypatch)
    made.owners[made.logs / "server" / "stdout.log"] = CONTAINER_ROOT
    return made


def test_a_containers_files_are_handed_back_after_down_and_before_the_sweep(teardown):
    """The first service's image runs as root over logs/, and only once."""
    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "run", "sweep"]
    command = teardown.commands[2]
    assert command[:-1] == [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--platform",
        "linux/amd64",
        "--name",
        "0-handshake-hand-back",
        "--network",
        "none",
        "--user",
        "0:0",
        "-v",
        f"{teardown.logs}:/hand-back/logs",
        "--entrypoint",
        "/bin/bash",
        "picoquic-rfc9000:latest",
        "-c",
    ]
    assert teardown.limit == 60
    assert teardown.records.warnings == []


def test_the_ticket_folder_docker_made_is_handed_back_too(teardown):
    """A ticket/ that docker made as root is another user's though it is empty."""
    teardown.owners.clear()
    teardown.ticket.mkdir()
    teardown.owners[teardown.ticket] = CONTAINER_ROOT

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "run", "sweep"]
    command = teardown.commands[2]
    mounts = [command[i + 1] for i, word in enumerate(command) if word == "-v"]
    assert mounts == [
        f"{teardown.logs}:/hand-back/logs",
        f"{teardown.ticket}:/hand-back/ticket",
    ]


def test_a_failed_down_still_hands_the_files_back(teardown):
    """The files go back, then the error of compose down is raised as before."""
    teardown.down_error = DockerComposeException("down failed", "docker", 1)

    with pytest.raises(DockerComposeException, match="down failed"):
        teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "run"]
    assert teardown.owners == {}


@pytest.mark.parametrize("case", ["own files", "root runs PANTHER", "no user ids"])
def test_nothing_runs_when_there_is_nothing_to_hand_back(teardown, monkeypatch, case):
    """No helper starts without another user's entry, for root, or off POSIX."""
    if case == "own files":
        teardown.owners.clear()
    elif case == "root runs PANTHER":
        teardown.host_user = 0
    else:
        monkeypatch.delattr(os, "getuid")

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "sweep"]
    assert teardown.records.warnings == []


def test_a_folder_that_is_a_link_is_left_out(teardown, tmp_path):
    """The files behind a linked ticket/ are not the run's to give away."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    teardown.ticket.symlink_to(elsewhere)

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "run", "sweep"]
    assert not any("ticket" in word for word in teardown.commands[2])


@pytest.mark.parametrize(
    "logs, reason",
    [
        ("missing", "logs is missing, a link or no folder"),
        ("a link", "logs is missing, a link or no folder"),
        ("a file", "logs is missing, a link or no folder"),
        ("another user's", "logs itself is another user's"),
    ],
)
@pytest.mark.parametrize("ticket_owner", [CONTAINER_ROOT, HOST_USER])
def test_no_container_runs_without_a_logs_folder_of_the_users(
    teardown, tmp_path, logs, reason, ticket_owner
):
    """The owner is read from logs/: without it, one WARNING, if any is needed."""
    teardown.owners.clear()
    teardown.ticket.mkdir()
    teardown.owners[teardown.ticket] = ticket_owner
    if logs == "another user's":
        teardown.owners[teardown.logs] = CONTAINER_ROOT
    else:
        teardown.logs.rename(tmp_path / "elsewhere")
        if logs == "a link":
            teardown.logs.symlink_to(tmp_path / "elsewhere")
        elif logs == "a file":
            teardown.logs.write_text("")

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "sweep"]
    if ticket_owner == HOST_USER and logs != "another user's":
        assert teardown.records.warnings == []
    else:
        (warning,) = teardown.records.warnings
        assert warning.endswith(reason)


def test_a_folder_of_the_users_that_cannot_be_listed_is_no_warning(
    teardown, monkeypatch
):
    """With nothing to hand back, the look at the owners says nothing."""
    teardown.owners.clear()
    closed = teardown.logs / "server"
    real_scandir = os.scandir

    def scandir(path):
        if Path(path) == closed:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "sweep"]
    assert teardown.records.warnings == []


def failed(stderr):
    """Return a docker run that ended with an error status and this stderr."""
    return subprocess.CompletedProcess([], 125, "", stderr)


@pytest.mark.parametrize(
    "answer, reason",
    [
        (failed("docker: No such image: picoquic\n"), "docker: No such image"),
        (failed("dial tcp: connection timed out\n"), "PANTHER: no answer in time"),
        (failed("Client.Timeout exceeded\n"), "PANTHER: no answer in time"),
        (FileNotFoundError(2, "No such file", "docker"), "No such file"),
        (
            OSError(errno.ETIMEDOUT, "Operation timed out"),
            "PANTHER: no answer in time",
        ),
        (
            subprocess.TimeoutExpired(["docker", "run"], 60),
            "PANTHER: no answer within 60 s",
        ),
        (subprocess.CompletedProcess([], 0, "", ""), "is still another user's"),
    ],
    ids=[
        "refused",
        "docker-timeout",
        "client-timeout",
        "no-docker",
        "network-mount",
        "too-long",
        "kept",
    ],
)
def test_a_failed_hand_back_is_one_warning(teardown, tmp_path, answer, reason):
    """The teardown goes on, unfailed, and no line reads as a test timeout."""
    teardown.answer = answer
    teardown.gives_back = False

    teardown.manager.teardown_services()

    assert teardown.order[-1] == "sweep"
    assert len(teardown.records.warnings) == 1, teardown.records.warnings
    warning = teardown.records.warnings[0]
    assert warning.startswith("Could not hand the containers' files under")
    assert str(teardown.output_dir) in warning
    assert reason in warning
    said = "\n".join(text for _level, text in teardown.records.lines)
    (teardown.output_dir / "test.log").write_text(said)
    (test,) = StatusCollector(tmp_path).collect_experiment_summary().tests
    assert test.status is not TestStatus.TIMEOUT
    assert teardown.manager.teardown_error is None


def test_output_that_is_not_utf_8_is_no_failure(teardown):
    """A hand-back that worked is no WARNING, whatever docker printed."""
    teardown.answer = ODD_BYTE

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "run", "sweep"]
    assert teardown.owners == {}
    assert teardown.records.warnings == []


def test_a_helper_that_ran_out_of_time_is_removed(teardown):
    """The time limit stops the docker client, so its container is removed."""
    teardown.answer = subprocess.TimeoutExpired(["docker", "run"], 60)

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "run", "rm", "sweep"]
    assert teardown.commands[3] == ["docker", "rm", "-f", "0-handshake-hand-back"]
    assert teardown.limit == 10


@pytest.mark.parametrize(
    "removal, reason",
    [
        (failed("Error: removal is already in progress\n"), "already in progress"),
        (failed("i/o timed out\n"), "no answer in time"),
        (f"{ODD_BYTE}; exit 1", "is busy"),
    ],
    ids=["refused", "docker-timeout", "not-utf-8"],
)
def test_a_helper_that_docker_keeps_is_a_debug_line(teardown, removal, reason):
    """A docker rm that answers with an error is told, at DEBUG."""
    teardown.answer = subprocess.TimeoutExpired(["docker", "run"], 60)
    teardown.removal = removal

    teardown.manager.teardown_services()

    told = [
        (level, text)
        for level, text in teardown.records.lines
        if text.startswith("Could not remove container 0-handshake-hand-back: ")
    ]
    assert [level for level, _text in told] == ["DEBUG"]
    assert told[0][1].endswith(reason)
    (warning,) = teardown.records.warnings
    assert warning.endswith("PANTHER: no answer within 60 s")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "services:\n",
        "services: {}\n",
        "services:\n  server:\n",
        "services:\n  server:\n    platform: linux/amd64\n",
        "services:\n  server:\n    image:\n",
        "services:\n  server:\n    image: 7\n",
    ],
)
def test_a_compose_file_without_an_image_is_one_clear_warning(teardown, text):
    """Without an image to run there is no helper, and the teardown goes on."""
    teardown.manager.config_file_path.write_text(text)

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "sweep"]
    (warning,) = teardown.records.warnings
    assert warning.endswith("PANTHER: the Compose file names no image to run")


def test_a_platform_that_is_no_text_is_left_out(teardown):
    """Docker then takes the platform of the image."""
    teardown.manager.config_file_path.write_text(
        "services:\n  server:\n    image: picoquic\n    platform: 7\n"
    )

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "run", "sweep"]
    assert "--platform" not in teardown.commands[2]
    assert teardown.records.warnings == []


def test_a_broken_compose_file_is_a_warning_of_one_line(teardown):
    """Only the first line of the YAML reader's error is told."""
    teardown.manager.config_file_path.write_text("services: [")

    teardown.manager.teardown_services()

    assert teardown.order == ["kill", "down", "sweep"]
    (warning,) = teardown.records.warnings
    assert warning.endswith("PANTHER: while parsing a flow node")


def test_the_script_gives_every_folder_to_the_owner_of_logs(teardown, tmp_path):
    """The script, run by bash, passes chown the owner stat reads from logs/.

    ``stat`` and ``chown`` are stand-ins that write their arguments down, and
    the folders stand under tmp_path rather than at the container's root.
    """
    teardown.manager.teardown_services()
    script = teardown.commands[2][-1]
    mounted = tmp_path / "hand-back"
    (mounted / "logs").mkdir(parents=True)
    (mounted / "ticket").mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    told = tmp_path / "told"
    for name, says in (("stat", "echo 1000:1001"), ("chown", ":")):
        tool = tools / name
        tool.write_text(
            f'#!/bin/bash\nprintf "%s|" {name} "$@" >> "{told}"\n'
            f'echo >> "{told}"\n{says}\n'
        )
        tool.chmod(0o755)

    process = subprocess.Popen(
        ["/bin/bash", "-c", script.replace("/hand-back", str(mounted))],
        env={"PATH": f"{tools}:/usr/bin:/bin"},
        stderr=subprocess.PIPE,
        text=True,
    )
    _out, errors = process.communicate(timeout=30)

    assert (process.returncode, errors) == (0, "")
    assert told.read_text().splitlines() == [
        f"stat|-c|%u:%g|{mounted}/logs|",
        f"chown|-R|-h|-P|1000:1001|{mounted}/logs|{mounted}/ticket|",
    ]

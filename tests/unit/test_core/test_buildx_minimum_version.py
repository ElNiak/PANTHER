"""A Buildx build checks the Buildx version first and times out after 2 hours.

PANTHER's Buildx builds pass ``docker buildx build --debug``, which Buildx
accepts from 0.17.0 on; an older Buildx stops the build before it starts, with
a message naming the minimum and the installed version. Only a release is
compared: N.N.N, or Docker Desktop's N.N.N-desktop.N. A Buildx version that
cannot be read (no version number, a 0.0.0 placeholder, any other suffix such
as a development build's or a distro revision, a failed or timed-out read)
leaves the build to Buildx. A failed read of whether Buildx is there at all
(any OSError) means a build without Buildx, for the host's own platform. The
build's output is streamed: each line reaches the console and the build log,
flushed, before the build prints the next, and a build log that fails
mid-build leaves the rest of the relay whole. A failed build's whole stderr is
in its failure message. The build command has a 2-hour timeout, also for a
build that goes silent, a timed-out build's output so far goes to its build
log, and a timeout of the 5-second ``docker context`` calls before it is
reported as that command's timeout, not as a build timeout. A timed-out build
that leaves no build log (logging off, or a log that cannot be opened, written
or closed) logs its last lines at ERROR, its last line with no line end
included. A build made on the main thread starts its command in a session of
its own; one made on another thread keeps it in PANTHER's process group, and
its kill sends no group kill. A build that fails before its first line is read
(a thread that cannot be made or started, an interrupt while the threads
start, the parser's start), or whose relay stops early, is killed (on the main
thread its process group with it, by SIGKILL), and fails with its own error
or interrupt. A build whose kill is refused at the timeout ends with the
timeout once its command has ended. Once the command was waited for, its group
is not signalled while another process holds its process id, one PANTHER may
not signal included. A build that cannot start leaves the previous build log
as it was.
A build log that cannot be opened, written or closed, or a context restore
after the build that times out or fails, is logged at WARNING and leaves the
build's outcome and its console output as they were. Output the build or the
restore cannot decode has its bytes replaced and changes no outcome (the fake
command line decodes as a UTF-8 locale does); a character the log's encoding
cannot hold is written as ``?``. A build log at an absolute path is written even
when the working directory is gone, and the working directory is logged for a
relative one. A failed, timed-out or early-stopped build's exception reaches
no frame that still holds the build's parsed output, and a build killed before
its first line was read keeps none of the lines read as it was killed; the
build's frame still holds its result, and a timed-out build's captured output,
each with the whole output.
"""

import io
import logging
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Collection, Mapping
from unittest.mock import MagicMock, patch

import docker.errors
import pytest

from panther.core.docker_builder.docker_builder import (
    BUILDX_TIMEOUT_TAIL_LINES,
    DockerBuilder,
)
from panther.core.exceptions.fast_fail import DockerBuildException, PantherException

# The Docker command line is replaced at the subprocess boundary only.
SUBPROCESS_RUN = "panther.core.docker_builder.docker_builder.subprocess.run"
SUBPROCESS_POPEN = "panther.core.docker_builder.docker_builder.subprocess.Popen"
OS_KILLPG = "panther.core.docker_builder.docker_builder.os.killpg"
# Patching the module's os.kill patches it for the whole process: the fake
# hands any process id but a fake build's to the real one.
OS_KILL = "panther.core.docker_builder.docker_builder.os.kill"
REAL_OS_KILL = os.kill
REAL_POPEN = subprocess.Popen
BUILD_TIMEOUT = (
    "panther.core.docker_builder.docker_builder.BUILDX_BUILD_TIMEOUT_SECONDS"
)
# How long a fake build's pipe or process waits for the test or the build, at
# most, so a wrong build cannot hang the suite.
FAKE_WAIT_SECONDS = 5
DOCKER_MODULE = "panther.core.docker_builder.docker_builder.docker"
# The build log is opened through the module's ``open``.
MODULE_OPEN = "panther.core.docker_builder.docker_builder.open"
HOST_MACHINE = "panther.core.docker_builder.docker_builder.platform.machine"
BUILD_LOG_PATH = (
    "panther.core.docker_builder.docker_builder.DockerBuilder._get_build_log_path"
)
NEW_BUILDX = "github.com/docker/buildx v0.17.0 6ae7e64\n"
# The console line the build output parser logs after a build's last line.
BUILD_COMPLETE = "with buildx complete."
# The ERROR record of a timed-out build whose output no build log holds.
NO_BUILD_LOG = "timed out with no build log"

OLD_BUILDX = "github.com/docker/buildx v0.16.2 3f1f6d1\n"
BUILD = ["docker", "buildx", "build"]
CONTEXT_USE_DEFAULT = ["docker", "context", "use", "default"]
# A fake build's ``id_reused`` when the process that got its id is another
# user's, which PANTHER may not signal.
ANOTHER_USER = "another user"


def _as_text(output, kwargs):
    """Decode bytes output as ``subprocess.run`` does for a text call under UTF-8.

    ``subprocess.run`` decodes with the locale's preferred encoding and turns
    each carriage-return line end into a newline; this decodes as a UTF-8
    locale does and turns no line end into another.

    Args:
        output: What the command printed, as bytes or text, or None.
        kwargs: The call's keyword arguments.

    Returns:
        The output, decoded as UTF-8 with the call's ``errors`` when the call
        asks for text and the output is bytes; otherwise as given.

    Raises:
        UnicodeDecodeError: When the bytes are not UTF-8 and the call gives no
            ``errors`` that replaces them.
    """
    if isinstance(output, bytes) and kwargs.get("text"):
        return output.decode("utf-8", kwargs.get("errors") or "strict")
    return output


def _wait_until(condition):
    """Wait until ``condition()`` holds, ``FAKE_WAIT_SECONDS`` at most.

    Args:
        condition: A function of no argument.

    Returns:
        Whether the condition held before the time ran out.
    """
    deadline = time.monotonic() + FAKE_WAIT_SECONDS
    while not condition():
        if time.monotonic() >= deadline:
            return False
        threading.Event().wait(0.01)
    return True


class _FakePipe:
    """One text pipe of a fake ``docker buildx build``: its lines, then its end.

    Args:
        lines: The lines it gives, each with its line end.
        killed: The process's kill event.
        hangs: Whether it stays open after its lines until the kill, as the
            pipe of a build that went silent does.
        after: A pipe whose lines all go before this pipe's first, or None.
        gate: A function each line's number is given to before the line is,
            which may wait; or None.
    """

    def __init__(self, lines, killed, hangs=False, after=None, gate=None):
        """Store the lines; none is given yet."""
        self.lines = lines
        self.killed = killed
        self.hangs = hangs
        self.after = after
        self.gate = gate
        self.given = 0
        # Set when every line was given and the next one was asked for
        self.drained = threading.Event()
        self.closed = threading.Event()

    def readline(self):
        """Give the next line, or "" at the end."""
        if self.after is not None:
            self.after.drained.wait(FAKE_WAIT_SECONDS)
        if self.given < len(self.lines):
            if self.gate is not None:
                self.gate(self.given)
            self.given += 1
            return self.lines[self.given - 1]
        self.drained.set()
        if self.hangs:
            self.killed.wait(FAKE_WAIT_SECONDS)
        return ""

    def close(self):
        """Close the pipe."""
        self.closed.set()


class _FakeBuildProcess:
    """A ``docker buildx build`` started through ``subprocess.Popen``.

    Its stderr gives its lines only once its stdout has given all of its own,
    so the lines arrive stdout first, as one ``subprocess.run`` call returned
    them. A build that hangs prints its lines and then goes silent: a wait with
    a timeout raises ``TimeoutExpired`` once both pipes have given their lines,
    and only the kill ends the pipes; the wait after the kill returns once
    both pipes are closed. A wait with no timeout returns only after the wait
    with a timeout, so a test reads that timeout once the build has returned.
    ``returncode`` is None until a poll or a wait returns an exit code, as
    ``Popen.returncode`` is.

    Args:
        cmd: The command line.
        stdout: The lines of its stdout.
        stderr: The lines of its stderr.
        returncode: Its exit code when it ends by itself.
        hangs: Whether it goes silent after its lines until it is killed.
        gate: The stdout pipe's gate, or None.
    """

    def __init__(self, cmd, stdout, stderr, returncode, hangs, gate):
        """Start the process: its pipes and no wait yet."""
        self.cmd = cmd
        self.exit_code = returncode
        self.returncode = None
        self.hangs = hangs
        self.killed = threading.Event()
        self.timed_wait = threading.Event()
        self.wait_timeouts = []
        self.stdout = _FakePipe(stdout, self.killed, hangs, gate=gate)
        self.stderr = _FakePipe(stderr, self.killed, hangs, after=self.stdout)
        # Its process group's id, which only the fake killpg and kill know
        self.pid = id(self)
        # Whether another process holds its process id once it was waited
        # for; ANOTHER_USER when that process is one PANTHER may not signal
        self.id_reused = False

    def poll(self):
        """Return the exit code, or None while it runs."""
        if self.killed.is_set():
            code = -9
        else:
            code = None if self.hangs else self.exit_code
        if code is not None:
            self.returncode = code
        return code

    def wait(self, timeout=None):
        """Wait for the process to end, as ``Popen.wait`` does."""
        if timeout is None:
            self.timed_wait.wait(FAKE_WAIT_SECONDS)
        self.wait_timeouts.append(timeout)
        if timeout is not None:
            self.timed_wait.set()
            if self.hangs and not self.killed.is_set():
                self.stdout.drained.wait(FAKE_WAIT_SECONDS)
                self.stderr.drained.wait(FAKE_WAIT_SECONDS)
                raise subprocess.TimeoutExpired(self.cmd, timeout)
        elif self.killed.is_set():
            self.stdout.closed.wait(FAKE_WAIT_SECONDS)
            self.stderr.closed.wait(FAKE_WAIT_SECONDS)
        elif self.hangs:
            self.killed.wait(FAKE_WAIT_SECONDS)
        return self.poll()

    def kill(self):
        """Kill the process: a silent pipe ends."""
        self.killed.set()

    def kill_group(self):
        """Kill the process's group: the process with it."""
        self.kill()


def _lines_of(text):
    """Split text into lines as a text pipe gives them, line ends translated."""
    return io.StringIO(text, newline=None).readlines()


class FakeDockerCli:
    """The ``docker`` command line: records each call and its keyword arguments.

    ``docker buildx build`` runs through ``subprocess.Popen`` (a
    ``_FakeBuildProcess``); a ``subprocess.run`` of it fails the test. Output
    given as bytes reaches a call that asks for text decoded as ``subprocess``
    decodes it under a UTF-8 locale: UTF-8, with the call's ``errors`` (strict
    when it gives none). ``subprocess.run`` output has no newline translated;
    a build's pipes translate them, as a text pipe does.

    Args:
        buildx_version: What ``docker buildx version`` prints.
        context: What ``docker context show`` prints.
        build_timeout: Whether ``docker buildx build`` times out.
        context_use_timeout: Whether the 5-second ``docker context use default``
            times out.
        version_error: An error the second ``docker buildx version`` call
            raises: the first is the availability check, the second the
            minimum-version check.
        restore_timeout: Whether the 5-second ``docker context use <context>``
            that restores a non-default context times out.
        build_output: The stdout and stderr ``docker buildx build`` prints: a
            timed-out build prints them and goes silent, and a build that ends
            prints them, its stderr followed by ``build_error``.
        restore_error: An error the ``docker context use <context>`` that
            restores a non-default context raises.
        build_error: The stderr of a ``docker buildx build`` that exits 1;
            None for a build that succeeds.
        availability_error: An error the first ``docker buildx version`` call,
            the availability check, raises after it is recorded and counted.
        restore_output: The stdout of the ``docker context use <context>``
            that restores a non-default context.
        gate: The gate of the build's stdout pipe (see ``_FakePipe``), or
            None.
    """

    def __init__(
        self,
        buildx_version,
        context="default",
        build_timeout=False,
        context_use_timeout=False,
        version_error=None,
        restore_timeout=False,
        build_output=(None, None),
        restore_error=None,
        build_error=None,
        availability_error=None,
        restore_output="",
        gate=None,
    ):
        """Store the answers the fake command line gives."""
        self.buildx_version = buildx_version
        self.context = context
        self.build_timeout = build_timeout
        self.context_use_timeout = context_use_timeout
        self.version_error = version_error
        self.restore_timeout = restore_timeout
        self.build_output = build_output
        self.restore_error = restore_error
        self.build_error = build_error
        self.availability_error = availability_error
        self.restore_output = restore_output
        self.gate = gate
        self.version_reads = 0
        self.calls = []
        self.processes = []
        # The process group of each group kill, in order, and its signal
        self.group_kills = []
        self.group_kill_signals = []

    def run(self, cmd, *args, **kwargs):
        """Answer one ``subprocess.run`` call."""
        cmd = list(cmd)
        self.calls.append((cmd, kwargs))
        if cmd[:3] == ["docker", "buildx", "version"]:
            self.version_reads += 1
            if self.availability_error is not None and self.version_reads == 1:
                raise self.availability_error
            if self.version_error is not None and self.version_reads > 1:
                raise self.version_error
            return subprocess.CompletedProcess(cmd, 0, self.buildx_version, "")
        if cmd[:3] == ["docker", "context", "show"]:
            return subprocess.CompletedProcess(cmd, 0, self.context + "\n", "")
        if cmd == CONTEXT_USE_DEFAULT and kwargs.get("timeout") == 5:
            if self.context_use_timeout:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        restore = ["docker", "context", "use", self.context]
        if self.context != "default" and cmd == restore:
            if self.restore_timeout:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            if self.restore_error is not None:
                raise self.restore_error
            return subprocess.CompletedProcess(
                cmd, 0, _as_text(self.restore_output, kwargs), ""
            )
        if cmd[:3] == BUILD:
            raise AssertionError("a Buildx build runs through subprocess.Popen")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def popen(self, cmd, *args, **kwargs):
        """Start one ``subprocess.Popen`` call: a ``docker buildx build``."""
        cmd = list(cmd)
        self.calls.append((cmd, kwargs))
        if cmd[:3] != BUILD:
            raise AssertionError(f"no fake process for {cmd}")
        stdout, stderr = self.build_output
        stdout = _as_text(stdout, kwargs) or ""
        stderr = (_as_text(stderr, kwargs) or "") + (self.build_error or "")
        process = _FakeBuildProcess(
            cmd,
            _lines_of(stdout),
            _lines_of(stderr),
            returncode=0 if self.build_error is None else 1,
            hangs=self.build_timeout,
            gate=self.gate,
        )
        self.processes.append(process)
        return process

    def killpg(self, pgid, sig):
        """Kill the fake build whose process group ``pgid`` is, as ``os.killpg``."""
        self.group_kills.append(pgid)
        self.group_kill_signals.append(sig)
        for process in self.processes:
            if process.pid == pgid:
                process.kill_group()
                return
        raise ProcessLookupError(pgid)

    def kill(self, pid, sig):
        """Answer ``os.kill`` for a fake build's process id; pass any other on.

        SIGKILL ends a fake build that was not yet waited for. A fake build's
        id is held until the build was waited for, and after that only when
        another process got it; when that process is another user's, the
        signal is refused, as ``os.kill`` refuses it.
        """
        for process in self.processes:
            if process.pid == pid:
                if process.returncode is None:
                    if sig == signal.SIGKILL:
                        process.kill()
                    return
                if process.id_reused == ANOTHER_USER:
                    raise PermissionError(1, "Operation not permitted")
                if process.id_reused:
                    return
                raise ProcessLookupError(pid)
        return REAL_OS_KILL(pid, sig)

    def builds(self):
        """Return each ``docker buildx build`` call with its keyword arguments."""
        return [(cmd, kwargs) for cmd, kwargs in self.calls if cmd[:3] == BUILD]


class _Records(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        """Start with no records."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep one record."""
        self.records.append(record)


@pytest.fixture
def build_with(mock_docker_client, home, tmp_path):
    """Run one Buildx build of a BuildKit Dockerfile against a fake CLI.

    ``build_with.records()`` returns the records the builder's logger and its
    build output parser's logger emitted during the build, as (level, message)
    pairs; ``build_with.warnings()`` returns the WARNING messages among them.
    Both loggers are set to DEBUG for the build, so a level an earlier test
    gave them hides no record, and get their own levels back at teardown.
    """
    patches = []
    handler = _Records()
    levels = {}

    def build(cli, build_log_file=False):
        for target, fake in (
            (SUBPROCESS_RUN, cli.run),
            (SUBPROCESS_POPEN, cli.popen),
            (OS_KILLPG, cli.killpg),
            (OS_KILL, cli.kill),
        ):
            subprocess_patch = patch(target, side_effect=fake)
            subprocess_patch.start()
            patches.append(subprocess_patch)
        DockerBuilder.reset_singleton()
        with patch(DOCKER_MODULE) as docker_module:
            docker_module.from_env.return_value = mock_docker_client
            docker_module.errors = docker.errors
            builder = DockerBuilder(build_log_file=build_log_file)
        for logger in (builder.logger, builder.docker_logger.logger):
            if logger not in levels:
                levels[logger] = logger.level
                logger.addHandler(handler)
            logger.setLevel(logging.DEBUG)
        builder.client.images.get.side_effect = None
        builder.client.images.get.return_value = MagicMock(id="sha256:built")
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text(
            "FROM ubuntu:22.04\nRUN --mount=type=cache,target=/var/cache/apt true\n"
        )
        return builder.build_image(
            impl_name="picoquic",
            version="rfc9000",
            dockerfile_path=dockerfile,
            context_path=tmp_path,
            config={
                "build_mode": "",
                "runtime_mode": "minimal",
                "z3_source": "local",
                "commit": "abc123",
                "dependencies": {},
            },
        )

    def records():
        return [(record.levelno, record.getMessage()) for record in handler.records]

    def warnings():
        return [message for level, message in records() if level == logging.WARNING]

    build.records = records
    build.warnings = warnings
    yield build
    for logger, level in levels.items():
        logger.removeHandler(handler)
        logger.setLevel(level)
    # Last started, first stopped: a test that builds twice stacks the patches
    for subprocess_patch in reversed(patches):
        subprocess_patch.stop()
    DockerBuilder.reset_singleton()


@pytest.mark.parametrize(
    "version_output, installed",
    [
        (OLD_BUILDX, "0.16.2"),
        ("github.com/docker/buildx 0.12.1 0.12.1-0ubuntu1~22.04.1\n", "0.12.1"),
        ("github.com/docker/buildx v0.16.2-desktop.1 3f1f6d1\n", "0.16.2"),
    ],
)
def test_an_older_buildx_stops_the_build_before_it_starts(
    build_with, version_output, installed
):
    """Below 0.17.0 the build fails early, naming the minimum and the version."""
    cli = FakeDockerCli(version_output)

    with pytest.raises(DockerBuildException) as raised:
        build_with(cli)

    assert "0.17.0" in str(raised.value)
    assert installed in str(raised.value)
    assert cli.builds() == []


@pytest.mark.parametrize(
    "version_output",
    [
        "github.com/docker/buildx v0.17.0 6ae7e64\n",
        "github.com/docker/buildx v0.17.1-desktop.1 8d6d2c0\n",
        "github.com/docker/buildx v0.19.2-desktop.1 8d6d2c0\n",
        "github.com/docker/buildx 0.20.1 0.20.1-0ubuntu1~24.04.1\n",
        "github.com/docker/buildx v1.0.0 0123456\n",
    ],
)
def test_buildx_from_the_minimum_on_builds(build_with, version_output):
    """0.17.0 and every later release, bare or Docker Desktop's, build."""
    cli = FakeDockerCli(version_output)

    build_with(cli)

    assert len(cli.builds()) == 1


@pytest.mark.parametrize("version_output", ["", "default\n", "buildx dev\n"])
def test_an_unreadable_buildx_version_leaves_the_build_to_buildx(
    build_with, version_output
):
    """Output with no version number does not stop the build."""
    cli = FakeDockerCli(version_output)

    build_with(cli)

    assert len(cli.builds()) == 1


@pytest.mark.parametrize(
    "version_output",
    [
        # A Buildx built without a version: the version package's default
        "github.com/docker/buildx v0.0.0+unknown\n",
        # A development build, 23 commits after v0.16.2 (git describe, dirty)
        "github.com/docker/buildx v0.16.2-23-gabcdef0.m abcdef0123456789\n",
        "github.com/docker/buildx v0.12.1-4-g0123abc 0123abc\n",
    ],
)
def test_a_placeholder_or_development_buildx_version_leaves_the_build_to_buildx(
    build_with, version_output
):
    """0.0.0 and a git-describe development version are no version to compare."""
    cli = FakeDockerCli(version_output)

    build_with(cli)

    assert len(cli.builds()) == 1


@pytest.mark.parametrize(
    "version_output",
    [
        # git describe counted from a release candidate tag
        "github.com/docker/buildx v0.16.0-rc1-30-gabc1234 abc1234\n",
        # A release candidate
        "github.com/docker/buildx v0.16.2-rc1 3f1f6d1\n",
        # A Go pseudo-version, from 'go install' build info
        "github.com/docker/buildx v0.16.3-0.20240801123456-abcdef123456 abcdef1\n",
        # A distro revision
        "github.com/docker/buildx 0.16.2-1-gentoo 0\n",
        # A git-describe hash in upper case
        "github.com/docker/buildx v0.16.2-23-gABCDEF0 ABCDEF0\n",
    ],
)
def test_a_version_with_any_suffix_but_docker_desktops_leaves_the_build_to_buildx(
    build_with, version_output
):
    """Only N.N.N or N.N.N-desktop.N is compared; any other suffix goes on."""
    cli = FakeDockerCli(version_output)

    build_with(cli)

    assert len(cli.builds()) == 1


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(13, "Permission denied"),
        OSError(8, "Exec format error"),
        FileNotFoundError(2, "No such file or directory"),
    ],
)
def test_a_failed_buildx_version_read_leaves_the_build_to_buildx(build_with, error):
    """Any OSError from ``docker buildx version`` does not stop the build."""
    cli = FakeDockerCli(
        "github.com/docker/buildx v0.17.0 6ae7e64\n", version_error=error
    )

    build_with(cli)

    assert cli.version_reads == 2
    assert len(cli.builds()) == 1


@pytest.mark.parametrize(
    "error",
    [PermissionError(13, "Permission denied"), OSError(8, "Exec format error")],
    ids=["PermissionError", "ExecFormatError"],
)
@pytest.mark.parametrize(
    "machine, native", [("x86_64", "linux-amd64"), ("arm64", "linux-arm64")]
)
def test_a_failed_buildx_availability_read_builds_without_buildx(
    build_with, machine, native, error
):
    """An OSError from the availability read builds for the host, without Buildx."""
    cli = FakeDockerCli(NEW_BUILDX, availability_error=error)

    # The host is read through the stdlib module: patch it for the build only.
    with patch(HOST_MACHINE, return_value=machine):
        image_tag = build_with(cli)

    assert image_tag.endswith(native)
    assert cli.builds() == []
    assert cli.version_reads == 1


def test_the_build_command_has_a_two_hour_timeout(build_with):
    """The ``docker buildx build`` process is waited for 7200 seconds."""
    cli = FakeDockerCli("github.com/docker/buildx v0.17.0 6ae7e64\n")

    build_with(cli)

    [process] = cli.processes
    assert process.wait_timeouts[0] == 7200


def test_a_build_timeout_names_the_build_and_the_two_hour_limit(build_with):
    """A timed-out build is reported as a Buildx build that ran 2 hours."""
    cli = FakeDockerCli(
        "github.com/docker/buildx v0.17.0 6ae7e64\n", build_timeout=True
    )

    with pytest.raises(DockerBuildException) as raised:
        build_with(cli)

    message = str(raised.value)
    assert "Buildx build" in message
    assert "2 hours" in message
    assert "picoquic" in message
    assert "30 minutes" not in message


def test_a_context_switch_timeout_names_the_context_command(build_with):
    """A timed-out ``docker context use`` is reported as that command's timeout."""
    cli = FakeDockerCli(
        "github.com/docker/buildx v0.17.0 6ae7e64\n",
        context="desktop-linux",
        context_use_timeout=True,
    )

    with pytest.raises(DockerBuildException) as raised:
        build_with(cli)

    message = str(raised.value)
    assert " ".join(CONTEXT_USE_DEFAULT) in message
    assert "5 seconds" in message
    assert "Buildx build timeout" not in message
    assert "2 hours" not in message
    assert cli.builds() == []


def test_a_restore_timeout_after_a_build_timeout_keeps_the_build_timeout(
    build_with,
):
    """The context restore timing out does not replace the build's timeout."""
    cli = FakeDockerCli(
        "github.com/docker/buildx v0.17.0 6ae7e64\n",
        context="desktop-linux",
        build_timeout=True,
        restore_timeout=True,
    )

    with pytest.raises(DockerBuildException) as raised:
        build_with(cli)

    message = str(raised.value)
    assert "Buildx build timeout" in message
    assert "2 hours" in message
    assert "Docker context command" not in message
    assert raised.value.context["build_error"] == "Build timeout"


def test_a_restore_timeout_after_a_successful_build_keeps_the_image(build_with):
    """A build that succeeded is not reported as failed for the restore."""
    cli = FakeDockerCli(
        "github.com/docker/buildx v0.17.0 6ae7e64\n",
        context="desktop-linux",
        restore_timeout=True,
    )

    image_tag = build_with(cli)

    assert image_tag and "picoquic" in image_tag
    assert len(cli.builds()) == 1
    assert ["docker", "context", "use", "desktop-linux"] in [
        cmd for cmd, _ in cli.calls
    ]


@pytest.mark.parametrize(
    "stdout, stderr",
    [
        (b"#12 RUN make\n", b"#12 still compiling z3\n"),
        ("#12 RUN make\n", "#12 still compiling z3\n"),
    ],
    ids=["bytes", "str"],
)
def test_a_build_timeout_writes_the_output_so_far_to_the_build_log(
    build_with, tmp_path, monkeypatch, stdout, stderr
):
    """The build log holds what the build printed before it was stopped.

    The build's pipes give text, so the ``bytes`` arm checks that bytes given
    to the fake command line decode as the reader's text would.
    """
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(
        "github.com/docker/buildx v0.17.0 6ae7e64\n",
        build_timeout=True,
        build_output=(stdout, stderr),
    )

    with pytest.raises(DockerBuildException) as raised:
        build_with(cli, build_log_file=True)

    assert "2 hours" in str(raised.value)
    [log] = list(tmp_path.glob("*_buildx.log"))
    text = log.read_text()
    assert "#12 RUN make" in text
    assert "#12 still compiling z3" in text


def test_a_build_timeout_with_no_output_still_names_the_build(
    build_with, tmp_path, monkeypatch
):
    """A timed-out build that printed nothing is still reported as the timeout."""
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(
        "github.com/docker/buildx v0.17.0 6ae7e64\n", build_timeout=True
    )

    with pytest.raises(DockerBuildException) as raised:
        build_with(cli, build_log_file=True)

    assert "Buildx build timeout after 2 hours" in str(raised.value)


def _assert_the_outcome(build, cli, outcome, build_log_file=False):
    """Run ``build`` and check the build's own outcome came out.

    Args:
        build: The ``build_with`` fixture.
        cli: The fake command line.
        outcome: "success", "failure" or "timeout".
        build_log_file: Whether the build writes a build log.
    """
    if outcome == "success":
        image_tag = build(cli, build_log_file=build_log_file)
        assert image_tag and "picoquic" in image_tag
        return
    with pytest.raises(DockerBuildException) as raised:
        build(cli, build_log_file=build_log_file)
    if outcome == "failure":
        assert "Buildx build failed: ERROR x" in str(raised.value)
    else:
        assert "Buildx build timeout after 2 hours" in str(raised.value)
        assert raised.value.context["build_error"] == "Build timeout"


OUTCOMES = {
    "success": {},
    "failure": {"build_error": "ERROR x\n"},
    "timeout": {"build_timeout": True},
}


@pytest.mark.parametrize("outcome", list(OUTCOMES))
@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError(2, "No such file or directory: docker gone"),
        PermissionError(13, "Permission denied: docker gone"),
    ],
    ids=["FileNotFoundError", "PermissionError"],
)
def test_a_failed_context_restore_keeps_the_builds_outcome(build_with, outcome, error):
    """A restore that raises OSError is logged; the build's outcome stands."""
    cli = FakeDockerCli(
        NEW_BUILDX, context="desktop-linux", restore_error=error, **OUTCOMES[outcome]
    )

    _assert_the_outcome(build_with, cli, outcome)

    assert len(cli.builds()) == 1
    assert any(
        warning.startswith("Failed to restore original context:")
        and "desktop-linux" in warning
        and "docker gone" in warning
        for warning in build_with.warnings()
    )


@pytest.mark.parametrize("outcome", list(OUTCOMES))
def test_a_build_log_that_cannot_be_opened_keeps_the_builds_outcome(
    build_with, tmp_path, outcome
):
    """A build log in a missing directory is logged; the build's outcome stands."""
    missing = str(tmp_path / "missing_dir" / "x_buildx.log")
    cli = FakeDockerCli(NEW_BUILDX, **OUTCOMES[outcome])

    with patch(BUILD_LOG_PATH, return_value=missing):
        _assert_the_outcome(build_with, cli, outcome, build_log_file=True)

    assert any("x_buildx.log" in warning for warning in build_with.warnings())


@pytest.mark.parametrize("outcome", list(OUTCOMES))
def test_a_build_log_that_cannot_be_opened_still_shows_the_output(
    build_with, tmp_path, outcome
):
    """With no log file, the build's output still reaches the console.

    A build that ends relays its output and its complete line; a timed-out
    build logs its last lines at ERROR.
    """
    missing = str(tmp_path / "missing_dir" / "x_buildx.log")
    cli = FakeDockerCli(
        NEW_BUILDX, build_output=(b"#12 make running\n", None), **OUTCOMES[outcome]
    )

    with patch(BUILD_LOG_PATH, return_value=missing):
        _assert_the_outcome(build_with, cli, outcome, build_log_file=True)

    records = build_with.records()
    if outcome == "timeout":
        assert any(
            level == logging.ERROR
            and NO_BUILD_LOG in message
            and "picoquic" in message
            and "#12 make running" in message
            for level, message in records
        )
    else:
        assert any("#12 make running" in message for _, message in records)
        assert any(BUILD_COMPLETE in message for _, message in records)


class _DiskFull(io.TextIOWrapper):
    """A build log whose buffered text cannot reach the disk when it closes."""

    def close(self):
        """Close, then fail as a full disk does on the last flush."""
        super().close()
        raise OSError(28, "No space left on device")


@pytest.mark.parametrize("outcome", list(OUTCOMES))
def test_a_build_log_that_fails_on_close_keeps_the_builds_outcome(
    build_with, tmp_path, monkeypatch, outcome
):
    """A full disk at the log's last flush is logged; the build's outcome stands."""
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(
        NEW_BUILDX, build_output=(b"#12 RUN make\n", None), **OUTCOMES[outcome]
    )

    def open_on_a_full_disk(file, mode="r", **kwargs):
        if "w" not in mode:
            # The Dockerfile is read through the same ``open``
            return open(file, mode, **kwargs)
        return _DiskFull(io.BytesIO(), **{"encoding": "utf-8", **kwargs})

    with patch(MODULE_OPEN, side_effect=open_on_a_full_disk, create=True):
        _assert_the_outcome(build_with, cli, outcome, build_log_file=True)

    assert any("No space left" in warning for warning in build_with.warnings())


def test_a_build_timeout_keeps_output_the_locale_cannot_encode(
    build_with, tmp_path, monkeypatch
):
    """Under an ASCII locale the timed-out build's whole output reaches its log."""
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(
        NEW_BUILDX,
        build_timeout=True,
        build_output=(
            "#11 café ✔ done\n#12 RUN make\n".encode(),
            b"#12 still compiling z3\n",
        ),
    )

    def open_in_ascii(file, mode="r", **kwargs):
        if "w" in mode:
            kwargs.setdefault("encoding", "ascii")
        return open(file, mode, **kwargs)

    with patch(MODULE_OPEN, side_effect=open_in_ascii, create=True):
        _assert_the_outcome(build_with, cli, "timeout", build_log_file=True)

    [log] = list(tmp_path.glob("*_buildx.log"))
    text = log.read_text(encoding="ascii")
    assert "#11 caf? ? done" in text
    assert "#12 RUN make" in text
    assert "#12 still compiling z3" in text


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_a_build_whose_output_is_not_utf8_keeps_its_outcome(build_with, outcome):
    """A RUN step that prints bytes that are not UTF-8 changes no outcome."""
    cli = FakeDockerCli(
        NEW_BUILDX,
        build_output=(b"#11 caf\xe9 \xff running\n", None),
        **OUTCOMES[outcome],
    )

    _assert_the_outcome(build_with, cli, outcome)

    assert any("#11 caf� � running" in message for _, message in build_with.records())


@pytest.mark.parametrize("outcome", list(OUTCOMES))
def test_a_context_restore_whose_output_is_not_utf8_keeps_the_builds_outcome(
    build_with, outcome
):
    """A restore that prints bytes that are not UTF-8 changes no outcome."""
    cli = FakeDockerCli(
        NEW_BUILDX,
        context="desktop-linux",
        restore_output=b"Current context is now \xff\xfe\n",
        **OUTCOMES[outcome],
    )

    _assert_the_outcome(build_with, cli, outcome)

    assert ["docker", "context", "use", "desktop-linux"] in [
        cmd for cmd, _ in cli.calls
    ]


class _FailsOnWrite(io.TextIOWrapper):
    """A build log whose write number ``failing_write`` hits a full disk."""

    failing_write = 1

    def write(self, text):
        """Write, or fail as a full disk does on the failing write."""
        self.writes = getattr(self, "writes", 0) + 1
        if self.writes == self.failing_write:
            raise OSError(28, "No space left on device")
        return super().write(text)


class _FailsOnSecondWrite(_FailsOnWrite):
    """A build log whose second write hits a full disk."""

    failing_write = 2


class _ClosedOnSecondWrite(io.TextIOWrapper):
    """A build log that is closed under the build before its second write."""

    def write(self, text):
        """Write, or close the log first on the second write and fail."""
        self.writes = getattr(self, "writes", 0) + 1
        if self.writes == 2:
            self.close()
        return super().write(text)


def _opener(log_class, logs=None):
    """Return an ``open`` whose written files are ``log_class`` over memory.

    Args:
        log_class: The text file class a write-mode ``open`` returns.
        logs: A list each opened log is appended to, or None.

    Returns:
        A function with ``open``'s signature; a read still opens the file.
    """

    def open_log(file, mode="r", **kwargs):
        if "w" not in mode:
            # The Dockerfile is read through the same ``open``
            return open(file, mode, **kwargs)
        if issubclass(log_class, io.TextIOWrapper):
            log = log_class(io.BytesIO(), **{"encoding": "utf-8", **kwargs})
        else:
            log = log_class()
        if logs is not None:
            logs.append(log)
        return log

    return open_log


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_a_build_log_write_failure_keeps_the_console_output_and_the_complete_line(
    build_with, tmp_path, monkeypatch, outcome
):
    """A full disk while the log is written leaves the console relay whole."""
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(
        NEW_BUILDX,
        build_output=(b"#10 one\n#11 two\n#12 make running\n", None),
        **OUTCOMES[outcome],
    )

    with patch(MODULE_OPEN, side_effect=_opener(_FailsOnSecondWrite), create=True):
        _assert_the_outcome(build_with, cli, outcome, build_log_file=True)

    messages = [message for _, message in build_with.records()]
    assert any("No space left" in warning for warning in build_with.warnings())
    assert any("#12 make running" in message for message in messages)
    assert any(BUILD_COMPLETE in message for message in messages)


@pytest.mark.parametrize("seen_in", ["console", "build log"])
def test_a_buildx_build_logs_each_line_before_it_prints_the_next(
    build_with, tmp_path, monkeypatch, seen_in
):
    """A line reaches the console and the build log while the build runs.

    The fake build prints its second line only once its first is seen where
    ``seen_in`` names, or after ``FAKE_WAIT_SECONDS``: the first line, not
    the time, must let it go on.
    """
    monkeypatch.chdir(tmp_path)
    first, second = "#5 12.0 running tests", "#5 13.0 running more tests"
    released = []

    def first_line_seen():
        if seen_in == "console":
            return any(first in message for _, message in build_with.records())
        return any(first in log.read_text() for log in tmp_path.glob("*_buildx.log"))

    def gate(line_number):
        if line_number == 1:
            released.append(_wait_until(first_line_seen))

    cli = FakeDockerCli(
        NEW_BUILDX, build_output=(f"{first}\n{second}\n".encode(), None), gate=gate
    )

    _assert_the_outcome(build_with, cli, "success", build_log_file=True)

    assert released == [True]
    messages = [message for _, message in build_with.records()]
    [first_at] = [i for i, message in enumerate(messages) if first in message]
    [second_at] = [i for i, message in enumerate(messages) if second in message]
    assert first_at < second_at


def test_a_silent_buildx_build_still_times_out_after_two_hours(
    build_with, tmp_path, monkeypatch
):
    """A build that prints a line and goes silent is stopped at 2 hours."""
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(
        NEW_BUILDX, build_timeout=True, build_output=(b"#12 RUN make\n", None)
    )

    _assert_the_outcome(build_with, cli, "timeout", build_log_file=True)

    [process] = cli.processes
    assert process.wait_timeouts[0] == 7200
    [log] = list(tmp_path.glob("*_buildx.log"))
    assert "#12 RUN make" in log.read_text()
    assert not any(BUILD_COMPLETE in message for _, message in build_with.records())


@pytest.mark.parametrize(
    "log_class",
    [_ClosedOnSecondWrite, _FailsOnSecondWrite],
    ids=["ValueError", "OSError"],
)
def test_a_build_log_that_fails_mid_build_keeps_the_relay(
    build_with, tmp_path, monkeypatch, log_class
):
    """A log that fails on its second line leaves every line on the console.

    One WARNING names the log when the second line fails, the complete line
    comes after the last line, and the build still succeeds.
    """
    monkeypatch.chdir(tmp_path)
    lines = ["#10 one running", "#11 two running", "#12 three running"]
    cli = FakeDockerCli(
        NEW_BUILDX, build_output=("".join(f"{line}\n" for line in lines).encode(), None)
    )

    with patch(MODULE_OPEN, side_effect=_opener(log_class), create=True):
        _assert_the_outcome(build_with, cli, "success", build_log_file=True)

    messages = [message for _, message in build_with.records()]
    places = [
        [i for i, message in enumerate(messages) if line in message] for line in lines
    ]
    assert all(len(found) == 1 for found in places)
    places = [found[0] for found in places]
    assert places == sorted(places)
    [complete_at] = [
        i for i, message in enumerate(messages) if BUILD_COMPLETE in message
    ]
    assert complete_at > places[-1]
    [warning_at] = [
        i
        for i, message in enumerate(messages)
        if message.startswith("Could not write the Buildx build log")
    ]
    # Logged when the second line could not be written, before it is relayed
    assert places[0] < warning_at < places[1]


def test_a_failed_buildx_build_logs_its_whole_stderr(build_with):
    """A failed build's two-line stderr is whole in its exception and its ERROR."""
    stderr = (
        "#9 ERROR: process did not complete successfully: exit code: 2\n"
        "ERROR: failed to solve: process did not complete successfully\n"
    )
    cli = FakeDockerCli(NEW_BUILDX, build_error=stderr)

    with pytest.raises(DockerBuildException) as raised:
        build_with(cli)

    assert stderr in str(raised.value)
    assert any(
        level == logging.ERROR
        and message.startswith("Buildx build failed for")
        and stderr in message
        for level, message in build_with.records()
    )


# The lines a timed-out build printed, three more than the tail it logs at
# ERROR when no build log holds them: its stdout's lines, then its stderr's,
# the order the fake build prints them in.
TIMED_OUT_LINES = [
    f"#5 line {number:02d}" for number in range(1, BUILDX_TIMEOUT_TAIL_LINES + 3)
] + ["#12 RUN make"]
TIMED_OUT_OUTPUT = (
    "".join(f"{line}\n" for line in TIMED_OUT_LINES[:-1]).encode(),
    f"{TIMED_OUT_LINES[-1]}\n".encode(),
)


@pytest.mark.parametrize(
    "no_log", ["disabled", "unopenable", "write fails", "close fails"]
)
def test_a_timed_out_build_with_no_build_log_shows_its_last_lines(
    build_with, tmp_path, monkeypatch, no_log
):
    """A timed-out build whose output no log holds logs its last lines."""
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(NEW_BUILDX, build_timeout=True, build_output=TIMED_OUT_OUTPUT)
    log_class = {"write fails": _FailsOnWrite, "close fails": _DiskFull}.get(no_log)
    missing = str(tmp_path / "missing_dir" / "x_buildx.log")

    if no_log == "disabled":
        _assert_the_outcome(build_with, cli, "timeout")
    elif no_log == "unopenable":
        with patch(BUILD_LOG_PATH, return_value=missing):
            _assert_the_outcome(build_with, cli, "timeout", build_log_file=True)
    else:
        with patch(MODULE_OPEN, side_effect=_opener(log_class), create=True):
            _assert_the_outcome(build_with, cli, "timeout", build_log_file=True)

    [tail] = [
        message
        for level, message in build_with.records()
        if level == logging.ERROR and NO_BUILD_LOG in message
    ]
    header, *lines = tail.split("\n")
    assert "picoquic" in header
    assert lines == TIMED_OUT_LINES[-BUILDX_TIMEOUT_TAIL_LINES:]


def test_a_timed_out_build_that_printed_one_line_shows_it(build_with):
    """The tail of a one-line timed-out build reads right for a single line."""
    cli = FakeDockerCli(
        NEW_BUILDX, build_timeout=True, build_output=(b"#12 RUN make\n", None)
    )

    _assert_the_outcome(build_with, cli, "timeout")

    [tail] = [
        message
        for level, message in build_with.records()
        if level == logging.ERROR and NO_BUILD_LOG in message
    ]
    assert tail.endswith("its last output lines (1):\n#12 RUN make")


def test_a_timed_out_build_with_a_build_log_logs_no_tail(
    build_with, tmp_path, monkeypatch
):
    """A timed-out build's output in its build log is not repeated at ERROR."""
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(NEW_BUILDX, build_timeout=True, build_output=TIMED_OUT_OUTPUT)

    _assert_the_outcome(build_with, cli, "timeout", build_log_file=True)

    [log] = list(tmp_path.glob("*_buildx.log"))
    assert "#12 RUN make" in log.read_text()
    assert not any(NO_BUILD_LOG in message for _, message in build_with.records())


class _KeptStringIO(io.StringIO):
    """A text log in memory that keeps its text when it is closed."""

    def close(self):
        """Keep the text, then close."""
        self.text = self.getvalue()
        super().close()


def test_a_build_timeout_log_needs_no_text_wrapper(build_with):
    """A build log that is not an ``io.TextIOWrapper`` still keeps the timeout."""
    cli = FakeDockerCli(NEW_BUILDX, build_timeout=True, build_output=TIMED_OUT_OUTPUT)
    logs = []

    with patch(MODULE_OPEN, side_effect=_opener(_KeptStringIO, logs), create=True):
        _assert_the_outcome(build_with, cli, "timeout", build_log_file=True)

    [log] = logs
    assert "#12 RUN make" in log.text


def test_a_deleted_working_directory_keeps_an_absolute_build_log(
    build_with, tmp_path, monkeypatch
):
    """A build log at an absolute path is written when the working dir is gone."""
    gone = tmp_path / "gone"
    gone.mkdir()
    log = tmp_path / "logs" / "x_buildx.log"
    log.parent.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    cli = FakeDockerCli(NEW_BUILDX, build_output=(b"#12 make running\n", None))

    with patch(BUILD_LOG_PATH, return_value=str(log)):
        _assert_the_outcome(build_with, cli, "success", build_log_file=True)

    assert "#12 make running" in log.read_text()


@pytest.mark.parametrize(
    "relative, logged", [(True, True), (False, False)], ids=["relative", "absolute"]
)
def test_a_relative_build_log_logs_the_working_directory(
    build_with, tmp_path, monkeypatch, relative, logged
):
    """The DEBUG lines of a relative build log's path name the working directory.

    An absolute path needs no working directory, so none is read for it.
    """
    monkeypatch.chdir(tmp_path)
    log = "x_buildx.log" if relative else str(tmp_path / "x_buildx.log")
    cli = FakeDockerCli(NEW_BUILDX, build_output=(b"#12 make running\n", None))

    with patch(BUILD_LOG_PATH, return_value=log):
        _assert_the_outcome(build_with, cli, "success", build_log_file=True)

    working_directory = f"Current working directory: {os.getcwd()}"
    messages = [message for _, message in build_with.records()]
    assert (working_directory in messages) is logged
    assert "#12 make running" in (tmp_path / "x_buildx.log").read_text()


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_a_build_that_ends_keeps_output_the_locale_cannot_encode_in_its_log(
    build_with, tmp_path, monkeypatch, outcome
):
    """Under an ASCII locale a build that ends keeps its whole output in its log.

    test_a_build_timeout_keeps_output_the_locale_cannot_encode covers a
    timed-out build.
    """
    monkeypatch.chdir(tmp_path)
    cli = FakeDockerCli(
        NEW_BUILDX,
        build_output=("#11 café done\n#12 RUN make\n".encode(), None),
        **OUTCOMES[outcome],
    )

    def open_in_ascii(file, mode="r", **kwargs):
        if "w" in mode:
            kwargs.setdefault("encoding", "ascii")
        return open(file, mode, **kwargs)

    with patch(MODULE_OPEN, side_effect=open_in_ascii, create=True):
        _assert_the_outcome(build_with, cli, outcome, build_log_file=True)

    [log] = list(tmp_path.glob("*_buildx.log"))
    text = log.read_text(encoding="ascii")
    assert "#11 caf? done" in text
    assert "#12 RUN make" in text
    assert not any(
        "Error parsing output" in message for _, message in build_with.records()
    )


def _traceback_locals(error):
    """Yield every local of every frame an exception's tracebacks keep.

    The exceptions it was raised from or during are followed too, through both
    links: a kept exception keeps them, and their frames, as well. Frames of
    this test file are left out: they hold the test's own copy of the output.

    Args:
        error: The raised exception.

    Yields:
        Each local's value, frame by frame.
    """
    seen = set()
    pending = [error]
    while pending:
        error = pending.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        traceback = error.__traceback__
        while traceback is not None:
            if traceback.tb_frame.f_code.co_filename != __file__:
                yield from traceback.tb_frame.f_locals.values()
            traceback = traceback.tb_next
        pending.extend([error.__cause__, error.__context__])


def _as_output_line(item):
    """Return a container's item as an output line, its line end dropped.

    Args:
        item: One item of a container.

    Returns:
        An output record's (a dict's) ``stream``, or a text, without its line
        end; any other item as it is.
    """
    if isinstance(item, dict):
        item = item.get("stream", "")
    return item.strip("\r\n") if isinstance(item, str) else item


def _output_lines_in(value, lines, depth=1):
    """Return how many of a build's output lines a container holds.

    Args:
        value: A frame's local.
        lines: The build's output lines.
        depth: How many levels of an object's attributes are looked into.

    Returns:
        The items of ``value``, when it is a container other than a text, a
        bytes value or a mapping (a list, a tuple, a deque or a set), that are
        one of ``lines``, with or without its line end, or an output record (a
        dict) whose ``stream`` is one. For an object with attributes, the most
        any of its attributes holds, ``depth`` levels down; 0 for any other
        value.
    """
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        return 0
    if isinstance(value, Collection):
        return sum(1 for item in value if _as_output_line(item) in lines)
    if depth and hasattr(value, "__dict__"):
        return max(
            (
                _output_lines_in(attribute, lines, depth - 1)
                for attribute in vars(value).values()
            ),
            default=0,
        )
    return 0


def _queues_of(value):
    """Return the queues among an object's attributes.

    Args:
        value: A frame's local.

    Returns:
        Each attribute that is a ``queue.SimpleQueue``.
    """
    return [
        attribute
        for attribute in getattr(value, "__dict__", {}).values()
        if isinstance(attribute, queue.SimpleQueue)
    ]


@pytest.mark.parametrize(
    "outcome", ["failure", "timeout", "early stop", "killed before its first line"]
)
def test_a_failed_builds_exception_keeps_no_parsed_output_list(
    build_with, tmp_path, monkeypatch, outcome
):
    """No frame a failed build's exception keeps holds its parsed output.

    The fast-fail handler keeps a failed build's exception with its traceback,
    so a frame that held the parsed output would keep it for the process's
    life. A timed-out build's tail holds ``BUILDX_TIMEOUT_TAIL_LINES`` lines.
    The build's frame still holds its result, and a timed-out build's captured
    output, each with the whole output. A build whose relay stops early (a
    console handler that fails) has no result: the walk reaches the build
    itself, and neither its line lists nor its queue hold the output read. A
    build whose parser fails before its first line is read is first killed
    as the build ends, and its readers read its lines while that kill waits
    for them: the build keeps none of them.
    """
    monkeypatch.chdir(tmp_path)
    lines = tuple(
        f"#5 line {number:03d}" for number in range(3 * BUILDX_TIMEOUT_TAIL_LINES)
    )
    if outcome == "killed before its first line":
        _fail_the_parser(monkeypatch)
        error = PantherException
        cli = _CliWhoseBuildPrintsAsItIsKilled(
            [f"{line}\n" for line in lines], NEW_BUILDX
        )
    else:
        if outcome == "early stop":
            _relay_that_fails(monkeypatch)
            answers, error = {}, PantherException
        else:
            answers, error = OUTCOMES[outcome], DockerBuildException
        cli = FakeDockerCli(
            NEW_BUILDX,
            build_output=("".join(f"{line}\n" for line in lines).encode(), None),
            **answers,
        )

    with pytest.raises(error) as raised:
        build_with(cli)

    values = list(_traceback_locals(raised.value))
    if outcome in ("early stop", "killed before its first line"):
        # The walk reaches the build, which reads its output through a queue;
        # that queue does not show its items, so it has to be empty
        queues = [found for value in values for found in _queues_of(value)]
        assert queues
        assert all(found.empty() for found in queues)
    else:
        # The walk reaches the build's own frame: it keeps the build's result
        assert any(
            isinstance(value, subprocess.CompletedProcess)
            and lines[-1] in (value.stdout or "")
            for value in values
        )
    # Two levels down: an object's attribute can keep the lines in one of its own
    kept = max(_output_lines_in(value, lines, depth=2) for value in values)
    if outcome == "killed before its first line":
        # The readers read every line before the build was given up
        [process] = cli.processes
        assert process.stdout.drained.is_set()
        assert kept == 0
    else:
        assert kept <= BUILDX_TIMEOUT_TAIL_LINES


# How long after the killed build was waited for a pipe gives the bytes it
# still held: within the second the watchdog waits for the readers before it
# reports the timeout, or past it, within the second the relay still waits
# for the lines queued behind the timeout.
LATE_LINE_SECONDS = 0.2
LATER_LINE_SECONDS = 1.5


class _ProcessWithALateLine(_FakeBuildProcess):
    """A silent build whose stderr gives its last bytes only after the kill.

    Its stderr gives its lines, goes silent, and once the killed build was
    waited for gives one more line with no line end (a prompt), then ends:
    the order in which a real pipe's last bytes can reach the reader after
    the kill.

    Args:
        cmd: The command line.
        lines: The stderr lines given before the build goes silent.
        late_line: The line given after the kill.
        delay: How many seconds after the wait the late line is given.
    """

    def __init__(self, cmd, lines, late_line, delay):
        """Start the silent process."""
        super().__init__(cmd, [], [], returncode=0, hangs=True, gate=None)
        self.waited_after_kill = threading.Event()
        self.stderr = _PipeWithALateLine(lines, self, late_line, delay)

    def wait(self, timeout=None):
        """Wait as a silent build does; the wait after the kill returns at once."""
        if timeout is None and self.killed.is_set():
            self.wait_timeouts.append(timeout)
            self.waited_after_kill.set()
            return self.poll()
        return super().wait(timeout)


class _PipeWithALateLine(_FakePipe):
    """A silent pipe that gives one last line a moment after its build was waited for.

    Args:
        lines: The lines given before the pipe goes silent.
        process: The pipe's process.
        late_line: The line given after the kill, then the end.
        delay: How many seconds after the wait the late line is given.
    """

    def __init__(self, lines, process, late_line, delay):
        """Store the lines; none is given yet."""
        super().__init__(lines, process.killed, hangs=True)
        self.process = process
        self.late_line = late_line
        self.delay = delay

    def readline(self):
        """Give the lines, then after the kill the late line, then the end."""
        if self.given < len(self.lines):
            return super().readline()
        self.drained.set()
        if self.late_line is None:
            return ""
        self.process.waited_after_kill.wait(FAKE_WAIT_SECONDS)
        threading.Event().wait(self.delay)
        line, self.late_line = self.late_line, None
        return line


class _CliWithALateLine(FakeDockerCli):
    """A command line whose Buildx build goes silent and prints its prompt late.

    Args:
        delay: How many seconds after the killed build was waited for its
            prompt is printed.
        *args: ``FakeDockerCli``'s arguments.
        **kwargs: ``FakeDockerCli``'s keyword arguments.
    """

    def __init__(self, delay, *args, **kwargs):
        """Store the delay and the answers the fake command line gives."""
        super().__init__(*args, **kwargs)
        self.delay = delay

    def popen(self, cmd, *args, **kwargs):
        """Start the build as a ``_ProcessWithALateLine``."""
        cmd = list(cmd)
        self.calls.append((cmd, kwargs))
        process = _ProcessWithALateLine(
            cmd, ["#5 full line\n"], "#6 prompt> ", self.delay
        )
        self.processes.append(process)
        return process


@pytest.mark.parametrize(
    "build_log_file, delay",
    [
        (True, LATE_LINE_SECONDS),
        (False, LATE_LINE_SECONDS),
        (True, LATER_LINE_SECONDS),
    ],
    ids=["build log", "no log", "after the readers' second"],
)
def test_a_timed_out_builds_last_partial_line_is_kept(
    build_with, tmp_path, monkeypatch, build_log_file, delay
):
    """A line the build printed with no line end before it hung is not lost.

    The kill ends the pipes, and their last bytes can reach the reader after
    the kill: they still reach the build log, or the ERROR that names the
    last lines when there is no build log, also when they come after the
    second the readers are waited for, and so after the timeout was reported.
    """
    monkeypatch.chdir(tmp_path)
    cli = _CliWithALateLine(delay, NEW_BUILDX, build_timeout=True)

    with pytest.raises(DockerBuildException) as raised:
        build_with(cli, build_log_file=build_log_file)

    assert "2 hours" in str(raised.value)
    if build_log_file:
        [log] = list(tmp_path.glob("*_buildx.log"))
        assert "#6 prompt>" in log.read_text()
    else:
        [tail] = [
            message
            for level, message in build_with.records()
            if level == logging.ERROR and NO_BUILD_LOG in message
        ]
        assert "#6 prompt>" in tail


class _CliThatCannotStartTheBuild(FakeDockerCli):
    """A command line whose ``docker buildx build`` cannot be started."""

    def popen(self, cmd, *args, **kwargs):
        """Record the call, then fail as a missing docker command does."""
        self.calls.append((list(cmd), kwargs))
        raise FileNotFoundError(2, "No such file or directory", "docker")


def test_a_build_that_cannot_start_leaves_the_previous_build_log(
    build_with, tmp_path, monkeypatch
):
    """A build whose command cannot be started does not empty the last build log."""
    monkeypatch.chdir(tmp_path)
    build_with(
        FakeDockerCli(NEW_BUILDX, build_output=(b"#1 built\n", None)),
        build_log_file=True,
    )
    [log] = list(tmp_path.glob("*_buildx.log"))
    before = log.read_text()
    assert "#1 built" in before

    with pytest.raises(PantherException):
        build_with(_CliThatCannotStartTheBuild(NEW_BUILDX), build_log_file=True)

    assert log.read_text() == before


class _StillRunningProcess(_FakeBuildProcess):
    """A build that keeps running: its timed wait lasts until it is killed.

    A wait after the kill returns at once, as the wait for a killed process
    does, whether or not its pipes were read to their ends.
    """

    def wait(self, timeout=None):
        """Wait until the kill, as a build far from its 2-hour limit does."""
        self.wait_timeouts.append(timeout)
        if self.killed.is_set():
            return self.poll()
        if timeout is None:
            self.killed.wait(FAKE_WAIT_SECONDS)
            return self.poll()
        self.timed_wait.set()
        if not self.killed.wait(FAKE_WAIT_SECONDS):
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        return self.poll()


class _CliWithARunningBuild(FakeDockerCli):
    """A command line whose Buildx build keeps running until it is killed."""

    def popen(self, cmd, *args, **kwargs):
        """Start the build as a ``_StillRunningProcess``."""
        cmd = list(cmd)
        self.calls.append((cmd, kwargs))
        process = _StillRunningProcess(
            cmd, ["#5 12.0 running tests\n"], [], returncode=0, hangs=True, gate=None
        )
        self.processes.append(process)
        return process


class _ProcessThatPrintsAsItIsKilled(_StillRunningProcess):
    """A running build whose stdout gives its lines only once it is killed.

    Its readers so read and queue every line while the kill waits for them,
    as a build's last output can reach its pipe while it is killed.

    Args:
        cmd: The command line.
        lines: The lines of its stdout, each with its line end.
    """

    def __init__(self, cmd, lines):
        """Start the running process; its stdout waits for the kill."""
        super().__init__(
            cmd, lines, [], returncode=0, hangs=True, gate=self._after_the_kill
        )

    def _after_the_kill(self, line_number):
        """Hold each line until the process is killed."""
        self.killed.wait(FAKE_WAIT_SECONDS)


class _CliWhoseBuildPrintsAsItIsKilled(FakeDockerCli):
    """A command line whose running Buildx build prints its output as it is killed.

    Args:
        lines: The lines of the build's stdout, each with its line end.
        *args: ``FakeDockerCli``'s arguments.
        **kwargs: ``FakeDockerCli``'s keyword arguments.
    """

    def __init__(self, lines, *args, **kwargs):
        """Store the build's lines and the answers the fake command line gives."""
        super().__init__(*args, **kwargs)
        self.lines = lines

    def popen(self, cmd, *args, **kwargs):
        """Start the build as a ``_ProcessThatPrintsAsItIsKilled``."""
        cmd = list(cmd)
        self.calls.append((cmd, kwargs))
        process = _ProcessThatPrintsAsItIsKilled(cmd, self.lines)
        self.processes.append(process)
        return process


def _first_cause(error):
    """Return the error a chain of ``raise ... from`` started from.

    Args:
        error: The error a build raised.

    Returns:
        The last ``__cause__`` of the chain; ``error`` when it has none.
    """
    while error.__cause__ is not None:
        error = error.__cause__
    return error


def _thread_that_cannot_start(name):
    """Return a setup that makes the build's thread ``name`` fail to start.

    Args:
        name: The thread's name.

    Returns:
        A function of ``monkeypatch`` that patches ``threading.Thread.start`` to
        raise, as a full thread table does, and returns the error's message.
    """

    def fail(monkeypatch):
        real_start = threading.Thread.start

        def start(thread):
            if thread.name == name:
                raise RuntimeError("can't start new thread")
            return real_start(thread)

        monkeypatch.setattr(threading.Thread, "start", start)
        return "can't start new thread"

    return fail


def _interrupt_as_the_watchdog_starts(monkeypatch):
    """Raise an interrupt as the build's watchdog starts, as a Ctrl-C then does.

    Args:
        monkeypatch: The test's monkeypatch.

    Returns:
        The interrupt's message.
    """
    real_start = threading.Thread.start

    def start(thread):
        if thread.name == "build-watchdog":
            raise KeyboardInterrupt("interrupted as the watchdog starts")
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    return "interrupted as the watchdog starts"


def _reader_that_cannot_be_made(monkeypatch):
    """Make the build's stdout reader fail as its thread is made.

    Args:
        monkeypatch: The test's monkeypatch.

    Returns:
        The error's message.
    """
    real_init = threading.Thread.__init__

    def init(thread, *args, **kwargs):
        if kwargs.get("name") == "build-stdout-reader":
            raise RuntimeError("the reader could not be made")
        real_init(thread, *args, **kwargs)

    monkeypatch.setattr(threading.Thread, "__init__", init)
    return "the reader could not be made"


def _fail_the_parser(monkeypatch):
    """Make the build output parser raise before it reads the first line.

    Args:
        monkeypatch: The test's monkeypatch.

    Returns:
        The error's message.
    """
    monkeypatch.setattr(
        "panther.core.docker_builder.utils.docker_output_parser."
        "DockerOutputParser.log_docker_output",
        MagicMock(side_effect=RuntimeError("the parser failed")),
    )
    return "the parser failed"


@pytest.mark.parametrize(
    "fail, error",
    [
        (_thread_that_cannot_start("build-watchdog"), PantherException),
        (_thread_that_cannot_start("build-stdout-reader"), PantherException),
        (_reader_that_cannot_be_made, PantherException),
        (_fail_the_parser, PantherException),
        (_interrupt_as_the_watchdog_starts, KeyboardInterrupt),
    ],
    ids=[
        "a thread cannot start",
        "a reader cannot start",
        "a reader cannot be made",
        "the parser fails first",
        "an interrupt as a thread starts",
    ],
)
def test_a_build_that_fails_before_its_first_line_is_read_is_killed(
    build_with, tmp_path, monkeypatch, fail, error
):
    """An error between the build's start and its first line kills the build.

    Nothing reads the build's output then, so nothing else would stop the
    docker command before its 2-hour limit. The build fails with that error,
    not with one from stopping the build; an interrupt (Ctrl-C) reaches the
    caller as it is.
    """
    monkeypatch.chdir(tmp_path)
    message = fail(monkeypatch)
    cli = _CliWithARunningBuild(NEW_BUILDX)

    with pytest.raises(error) as raised:
        build_with(cli)

    [process] = cli.processes
    assert process.killed.is_set()
    assert str(_first_cause(raised.value)) == message


def _relay_that_fails(monkeypatch):
    """Make logging a build's line raise, as a broken console handler does.

    Args:
        monkeypatch: The test's monkeypatch.

    Returns:
        The error's message.
    """
    monkeypatch.setattr(
        "panther.core.docker_builder.utils.docker_output_parser."
        "DockerOutputParser.log_message_with_level",
        MagicMock(side_effect=RuntimeError("a console handler failed")),
    )
    return "a console handler failed"


def test_a_build_whose_relay_stops_early_is_killed(build_with, tmp_path, monkeypatch):
    """An error while a running build's line is logged kills the build.

    The build keeps running after its first line; logging that line raises
    (as a broken console handler does), which stops the relay, and the build
    is killed and reported failed instead of left running.
    """
    monkeypatch.chdir(tmp_path)
    message = _relay_that_fails(monkeypatch)
    cli = _CliWithARunningBuild(NEW_BUILDX)

    with pytest.raises(PantherException) as raised:
        build_with(cli)

    [process] = cli.processes
    assert process.killed.is_set()
    assert str(_first_cause(raised.value)) == message


class _CliWhoseGroupKillIsRefused(_CliWithARunningBuild):
    """A command line whose build's process group cannot be signalled.

    macOS refuses to signal a process group whose processes have all exited
    but were not yet waited for.
    """

    def killpg(self, pgid, sig):
        """Refuse the group kill, as ``os.killpg`` does then."""
        raise PermissionError(1, "Operation not permitted")


def test_a_refused_group_kill_still_kills_the_build(build_with, tmp_path, monkeypatch):
    """A build whose group kill is refused is still killed, and fails with its error."""
    monkeypatch.chdir(tmp_path)
    message = _relay_that_fails(monkeypatch)
    cli = _CliWhoseGroupKillIsRefused(NEW_BUILDX)

    with pytest.raises(PantherException) as raised:
        build_with(cli)

    [process] = cli.processes
    assert process.killed.is_set()
    assert str(_first_cause(raised.value)) == message


class _CliWhoseKillsAreRefused(FakeDockerCli):
    """A command line whose Buildx build is a real command that no kill reaches.

    The kill of a command that runs as another user is refused so.

    Args:
        buildx_version: What ``docker buildx version`` prints.
        script: The shell script that runs as the build.
    """

    def __init__(self, buildx_version, script):
        """Store the script."""
        super().__init__(buildx_version)
        self.script = script

    def popen(self, cmd, *args, **kwargs):
        """Start the script in the build's place."""
        self.calls.append((list(cmd), kwargs))
        return REAL_POPEN(["sh", "-c", self.script], *args, **kwargs)

    def killpg(self, pgid, sig):
        """Refuse the group kill."""
        raise PermissionError(1, "Operation not permitted")

    def kill(self, pid, sig):
        """Refuse every signal; signal 0 only asks for the process."""
        if sig == 0:
            return REAL_OS_KILL(pid, sig)
        raise PermissionError(1, "Operation not permitted")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize(
    "script",
    ["echo started; sleep 1", "sleep 30 & echo $! > sleeper; echo started; sleep 1"],
    ids=["its pipes end with it", "another process holds its pipes"],
)
def test_a_build_whose_kill_is_refused_at_the_timeout_still_times_out(
    build_with, tmp_path, monkeypatch, script
):
    """A refused kill ends the watchdog, and the build ends with the timeout.

    The build then ends once the command has ended by itself, also when a
    process it started still holds its pipes. It runs on another thread, so a
    wait without an end fails the test in place of hanging it.
    """
    monkeypatch.setattr(BUILD_TIMEOUT, 0.2)
    cli = _CliWhoseKillsAreRefused(NEW_BUILDX, script)
    raised = []

    def build():
        try:
            build_with(cli)
        except BaseException as error:
            raised.append(error)

    building = threading.Thread(target=build, daemon=True)
    building.start()
    building.join(3 * FAKE_WAIT_SECONDS)
    if "sleeper" in script:
        REAL_OS_KILL(int((tmp_path / "sleeper").read_text()), signal.SIGKILL)

    assert not building.is_alive()
    [error] = raised
    assert "Buildx build timeout" in str(error)
    assert any("started" in message for _, message in build_with.records())


def test_an_early_stopped_build_kills_its_process_group_once(
    build_with, tmp_path, monkeypatch
):
    """A build whose relay stops early gets one group kill, not one per close.

    Once the group was killed and its readers have stopped, a further close
    signals no process group: the build's process id may belong to another
    process by then.
    """
    monkeypatch.chdir(tmp_path)
    _relay_that_fails(monkeypatch)
    cli = _CliWithARunningBuild(NEW_BUILDX)

    with pytest.raises(PantherException):
        build_with(cli)

    [process] = cli.processes
    assert cli.group_kills == [process.pid]


def test_a_buildx_build_starts_in_a_session_of_its_own_and_its_group_gets_sigkill(
    build_with, tmp_path, monkeypatch
):
    """A build made on the main thread starts in a session, and a group, of its own.

    Without it, the group kill finds no group with the command's id and only
    the command itself is killed. Every group kill sends SIGKILL, which a
    process cannot catch.
    """
    monkeypatch.chdir(tmp_path)
    _relay_that_fails(monkeypatch)
    cli = _CliWithARunningBuild(NEW_BUILDX)

    with pytest.raises(PantherException):
        build_with(cli)

    [(_, kwargs)] = cli.builds()
    assert kwargs.get("start_new_session") is True
    assert cli.group_kill_signals
    assert set(cli.group_kill_signals) == {signal.SIGKILL}


def test_a_buildx_build_made_on_another_thread_stays_in_panthers_process_group(
    build_with, tmp_path, monkeypatch
):
    """A build made off the main thread is left where a terminal's Ctrl-C reaches it.

    Only the main thread gets PANTHER's interrupt, which kills the build's
    group as it unwinds. A build made on another thread (the web UI's worker)
    starts in PANTHER's process group, and its kill sends no group kill, which
    would reach PANTHER's own group: only the command itself is killed.
    """
    monkeypatch.chdir(tmp_path)
    _relay_that_fails(monkeypatch)
    cli = _CliWithARunningBuild(NEW_BUILDX)
    raised = []

    def build_on_a_worker():
        try:
            build_with(cli)
        except PantherException as error:
            raised.append(error)

    worker = threading.Thread(target=build_on_a_worker, name="build-caller")
    worker.start()
    worker.join(FAKE_WAIT_SECONDS)

    assert not worker.is_alive()
    [error] = raised
    assert str(_first_cause(error)) == "a console handler failed"
    [process] = cli.processes
    [(_, kwargs)] = cli.builds()
    assert kwargs.get("start_new_session") is False
    assert cli.group_kills == []
    assert process.killed.is_set()


class _ProcessWhosePipeOutlivesIt(_FakeBuildProcess):
    """A build whose command has ended while a process it started holds its pipes.

    The command exits 0 at once. Its pipes give their lines, then stay open
    until the command's process group is killed (the process holding them is
    in it), or ``FAKE_WAIT_SECONDS`` pass. A kill of the command itself does
    nothing, as ``Popen.kill`` does once the command was waited for.

    Args:
        cmd: The command line.
        lines: The lines of its stdout.
        id_reused: Whether another process holds its process id once it was
            waited for; ``ANOTHER_USER`` when that process is another user's.
    """

    def __init__(self, cmd, lines, id_reused):
        """Start the process: its command has ended, its pipes are open."""
        super().__init__(cmd, lines, [], returncode=0, hangs=False, gate=None)
        self.id_reused = id_reused
        self.group_killed = threading.Event()
        self.stdout = _FakePipe(lines, self.group_killed, hangs=True)
        self.stderr = _FakePipe([], self.group_killed, hangs=True, after=self.stdout)

    def kill(self):
        """Do nothing: the command has ended."""

    def kill_group(self):
        """Kill the group: the process holding the pipes ends them."""
        self.group_killed.set()


class _CliWhoseBuildEndsBeforeItsOutput(FakeDockerCli):
    """A command line whose Buildx build ends while its pipes stay open.

    Args:
        id_reused: Whether another process holds the build's process id once
            it was waited for; ``ANOTHER_USER`` when that process is another
            user's.
        *args: ``FakeDockerCli``'s arguments.
        **kwargs: ``FakeDockerCli``'s keyword arguments.
    """

    def __init__(self, id_reused, *args, **kwargs):
        """Store whether the id is reused and the answers the CLI gives."""
        super().__init__(*args, **kwargs)
        self.id_reused = id_reused

    def popen(self, cmd, *args, **kwargs):
        """Start the build as a ``_ProcessWhosePipeOutlivesIt``."""
        cmd = list(cmd)
        self.calls.append((cmd, kwargs))
        process = _ProcessWhosePipeOutlivesIt(
            cmd, ["#5 12.0 running tests\n"], self.id_reused
        )
        self.processes.append(process)
        return process


@pytest.mark.parametrize(
    "id_reused",
    [True, ANOTHER_USER],
    ids=["by a process PANTHER may signal", "by another user's process"],
)
def test_an_ended_build_whose_process_id_was_reused_gets_no_group_kill(
    build_with, tmp_path, monkeypatch, id_reused
):
    """A kill after the command was waited for spares a reused process id.

    The command has ended and was waited for, while a process it started
    still holds its pipe; by the kill, another process holds the command's
    process id. A group kill would then reach that process's group, so none
    is sent, also when that process is another user's and the check that
    the id is held is refused.
    """
    monkeypatch.chdir(tmp_path)
    _relay_that_fails(monkeypatch)
    cli = _CliWhoseBuildEndsBeforeItsOutput(id_reused, NEW_BUILDX)

    with pytest.raises(PantherException):
        build_with(cli)

    [process] = cli.processes
    assert process.returncode == 0
    assert cli.group_kills == []
    # Let the pipes end, so no reader outlives the test
    process.group_killed.set()


def test_an_ended_build_whose_pipe_is_still_held_has_its_group_killed(
    build_with, tmp_path, monkeypatch
):
    """A kill after the command was waited for still reaches its group.

    The command has ended and was waited for, while a process it started, in
    its group, still holds its pipe. No other process holds the command's
    process id, so the group is the build's own, and the group kill ends the
    pipe.
    """
    monkeypatch.chdir(tmp_path)
    _relay_that_fails(monkeypatch)
    cli = _CliWhoseBuildEndsBeforeItsOutput(False, NEW_BUILDX)

    with pytest.raises(PantherException):
        build_with(cli)

    [process] = cli.processes
    assert process.returncode == 0
    assert cli.group_kills == [process.pid]
    assert process.group_killed.is_set()

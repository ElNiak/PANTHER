"""DockerBuilder - Singleton Docker Management System.

This module provides a singleton DockerBuilder class that manages Docker operations
across the PANTHER framework. The singleton pattern ensures:

1. One Docker client connection at a time per application
2. Shared list of local images across all components
3. Consistent Docker configuration throughout the system
4. Reduced resource usage and connection overhead

Usage:
    # All of these return the same singleton instance
    builder1 = DockerBuilder()
    builder2 = DockerBuilder.get_instance()
    builder3 = SomeClass().docker_builder  # via DockerOperationsMixin

Note: Subsequent calls update the instance with what they are given: a global config
and an experiment context. On a later call, build log files follow the config's
docker.log_docker_image_build. They never move the Docker connection: only
``follow_docker_host`` does, to the server a loaded configuration's
docker.docker_host_override names, or back.

PANTHER compares no image with its source files. A caller that finds an image
under its name uses it as it is, unless the configuration forces a build;
``build_image`` always starts a build, and Docker's build cache decides which of
its steps run again. Just before a build starts, the record that earlier
versions kept for that comparison is deleted
(``caching.docker_registry.delete_earlier_build_record``).

Buildx builds run ``docker buildx build --debug``, which Docker Buildx accepts
from version 0.17.0 on (``BUILDX_MINIMUM_VERSION``). Before a Buildx build, the
builder reads ``docker buildx version``; an older Buildx stops the build before
it starts, with a message naming 0.17.0 and the installed version. Only a
release is compared (N.N.N, or Docker Desktop's N.N.N-desktop.N); a version it
cannot compare (none, the 0.0.0 placeholder, any other suffix such as a
development build's or a distro revision) leaves the build to Buildx. A Buildx
build's output is relayed line by line while the build runs: to the console at
the build output parser's levels, and to its build log, flushed after each
line. A build that fails keeps its whole stderr for its failure message. A
Buildx build is stopped after 2 hours (``BUILDX_BUILD_TIMEOUT_SECONDS``), also
when the ``docker`` command has ended but a process it started keeps its output
open; when no build log holds its output (logging off, or a log that cannot be
opened, written or closed), its last lines (``BUILDX_TIMEOUT_TAIL_LINES``) are
logged at ERROR. A build made on the main thread runs its ``docker`` command
in a process group of its own, which is killed at the limit and when the build
stops early (an error, PANTHER's own Ctrl-C or, in ``panther run``, a SIGTERM
or a closed terminal), so no process it started that is still in that group
(such as the Buildx plugin, if the docker CLI keeps it in its group) outlives
the build; one that left the group is not reached. Once the ``docker`` command
was waited for, the group is killed only while no other process holds its
process id. A terminal's Ctrl-C or hang-up no longer reaches that command
itself. A build made on another thread (the web UI's worker) keeps its command
in PANTHER's process group, so a terminal's Ctrl-C or hang-up still reaches
it; only the command itself is killed at the limit or on an early stop, and a
process it started that holds its output is not.
A Buildx build that cannot start leaves the previous build log as it was. A
build log, Buildx or standard, that cannot be opened, written or closed, or a
``docker context`` restore after a Buildx build that fails, is logged at
WARNING and leaves the build's outcome and its console output as they were.
A failed standard build's output is relayed to the console at the build
output parser's levels, also when no build log is kept, and its build log
ends with an ``ERROR:`` line naming the error. A Buildx build's output is
decoded with the locale's preferred encoding, replacing the bytes it cannot
decode. A character a build log's encoding cannot hold is written as ``?``.

The DEBUG lines that show a build's configuration, build arguments or Buildx
command mask the value of each sensitive key and what stands between ``://`` and
``@`` in an address (``panther.config.core.utils.sensitive_keys``); Docker
receives the values.
"""

import collections
import contextlib
import json
import logging
import os
import platform
import queue
import re
import signal
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Set,
    Union,
)

import docker
from docker.errors import BuildError, DockerException

from panther.config.core.utils.sensitive_keys import (
    mask_addresses,
    mask_sensitive,
    sensitive_placeholder,
)
from panther.core.docker_builder.utils.context_helper import _ensure_docker_host
from panther.core.docker_builder.utils.docker_output_parser import DockerOutputParser
from panther.core.exceptions.error_handler_mixin import ErrorHandlerMixin
from panther.core.exceptions.fast_fail import (
    DockerBuildException,
    ErrorCategory,
    ErrorSeverity,
    PantherException,
)
from panther.core.utils.logging_mixin import LoggerMixin

from .caching.docker_image_cache import PANTHER_BUILT_LABEL, DockerImageCache
from .caching.docker_registry import (
    DockerRegistry,
    DockerResource,
    DockerResourceType,
    delete_earlier_build_record,
)
from .tag_generator import declared_build_args, effective_source_repository
from .tag_generator import generate_image_tag as _generate_image_tag

if TYPE_CHECKING:
    from panther.config.core.models import GlobalConfig
    from panther.core.experiment_manager import ExperimentManager
    from panther.core.test_cases.test_interface_impl import ITestCase

# What a contact with a Docker server raises when it fails. The Docker SDK lets
# two kinds through as they are: a connection that breaks off once it was made
# (requests' errors are OSErrors) and an address with an impossible port or host.
CONTACT_ERRORS = (DockerException, OSError, ValueError)

# The oldest Docker Buildx that accepts ``docker buildx build --debug``.
BUILDX_MINIMUM_VERSION = (0, 17, 0)
# How long one ``docker buildx build`` may run.
BUILDX_BUILD_TIMEOUT_SECONDS = 2 * 60 * 60
# How many of a timed-out Buildx build's last output lines are logged at ERROR
# when no build log holds its output.
BUILDX_TIMEOUT_TAIL_LINES = 10
# How long a timed-out build's reader still relays its queued lines while it
# waits for its pipes' ends (a process the kill does not reach can keep one
# open).
_DRAIN_SECONDS = 1.0
# How long the wait for a build's next line lasts before Python gets to run the
# handler of a signal that arrived just before that wait began.
_SIGNAL_CHECK_SECONDS = 0.5
# How often a wait for a build's end looks whether the watchdog has seen it.
_END_CHECK_SECONDS = 0.01

# The build arguments a user's docker.build_args does not decide: a build sets
# them itself, or drops them. The last two have their own part of the image's name.
FRAMEWORK_BUILD_ARGS = frozenset(
    "VERSION DEPENDENCIES BUILD_MODE RUNTIME_MODE Z3_SOURCE BASE_IMAGE "
    "TARGETPLATFORM TARGETARCH TARGETOS BUILDPLATFORM BUILDARCH BUILDOS "
    "SOURCE_REPOSITORY DEBUG_CFLAGS".split()
)


def _captured_text(output) -> str:
    """Return what a timed-out command had printed, as text.

    ``subprocess.TimeoutExpired`` carries the output captured so far, or None.
    The Buildx build's streamed reader hands it text; ``subprocess.run`` gives
    it as bytes on POSIX, even when the call asked for text, so the bytes
    branch serves only a caller that passes ``subprocess.run``'s raw output,
    which no caller here does.

    Args:
        output: ``TimeoutExpired.stdout`` or ``TimeoutExpired.stderr``.

    Returns:
        str: Text as given; bytes decoded as UTF-8, with undecodable bytes
        replaced; "" for None.
    """
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""


class _StreamedBuildCommand:
    """A command whose output lines are read while it runs.

    The command's stdout and stderr are each read by a thread, and ``lines``
    yields their lines in the order they arrive. A command made on the main
    thread starts in a session, and so a process group, of its own, and every
    kill sends SIGKILL to that group; on every thread, each kill then gives the
    readers at most a second to read their pipes' ends. Once the command was
    waited for, a kill sends the group kill only while no process holds the
    command's process id: a process that holds it got the id reused, and only
    the command's own kill runs, which does nothing then. A watchdog kills the
    command when it runs past its timeout, or when it has ended but its output
    is still open at the timeout; ``lines`` kills it when the iteration stops
    early, and ``close`` when the command is still running or a reader still
    reads. On the main thread, a process the command started that holds its
    pipe and is still in its group is so killed with it at the limit and on an
    early stop, the pipes reach their ends, and the reader hands its output
    out once; a process that left the group (a session of its own) is not
    reached and can keep a pipe open. The cost of the group of its own: a
    terminal's Ctrl-C or hang-up no longer reaches the command. PANTHER kills
    the group as it unwinds: on its own Ctrl-C and, in ``panther run``, on a
    SIGTERM or a closed terminal (SIGHUP) too. If PANTHER ends without
    unwinding (a SIGKILL, or one of those two signals in another caller that
    builds on the main thread), the command runs on until it next writes
    output, or to its own end if it writes none. This was seen once with a real
    Buildx build, on macOS with Docker Desktop: a SIGHUP ended PANTHER, and the
    build was cancelled at about its next output. Only a command made on the
    main thread, where PANTHER's interrupt is raised, starts so. A command made
    on another thread (the web UI's worker) stays in PANTHER's process group,
    so a terminal's Ctrl-C or hang-up still reaches it, and its kills send no
    group kill: a process it started that holds its pipe is not killed with it
    at the limit or on an early stop. The readers then keep storing that
    process's output, after ``discard_output`` too, and each wait of at most a
    second for the pipes' ends lasts its full second, so a timeout can be
    raised seconds after its limit. The output is decoded with the locale's
    preferred encoding, replacing the bytes it cannot decode, as
    ``subprocess.run(text=True, errors="replace")`` decodes it.

    The handler of a signal (Ctrl-C's, or those of ``panther run``) can raise
    between two steps of the main thread, and it runs only between two steps
    or when the signal interrupts a wait. So a thread that reads the build
    never uses a ``queue.Queue``, nor ``Popen``'s ``poll`` or ``kill``: each
    takes a lock in Python code, and an exception right after that leaves the
    lock held, which hangs the next one that takes it. And while the command
    may still run, no wait is without a limit: a signal that arrives just
    before a wait begins does not interrupt it.

    Args:
        cmd: The command line.
        cwd: The directory the command runs in.
        timeout: How many seconds the command and its output may last.

    Raises:
        OSError: When the command cannot be started.
        RuntimeError: When a reader or the watchdog cannot start; it is
            re-raised after the command is killed.
        KeyboardInterrupt: When an interrupt arrives while the readers and
            the watchdog are made and started; it is re-raised after the
            command is killed.
        SystemExit: When a SIGTERM or SIGHUP of ``panther run`` arrives then;
            it is re-raised likewise.
    """

    # What a reader queues when its pipe ends, and the watchdog on a timeout
    _PIPE_ENDED = object()
    _TIMED_OUT = object()

    def __init__(self, cmd: List[str], cwd: str, timeout: float):
        """Start the command, its two pipe readers and its watchdog."""
        self.cmd = cmd
        self.timeout = timeout
        self.returncode: Optional[int] = None
        self._stdout_lines: List[str] = []
        self._stderr_lines: List[str] = []
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._timed_out = threading.Event()
        # Set by who waited for the command: the watchdog, or close()
        self._exit_code: Optional[int] = None
        self._pipes_ended = 0
        # Set before the start, so close() works whatever fails after it
        self._readers: List[threading.Thread] = []
        # Only the main thread gets PANTHER's interrupt, which kills the group
        # as it unwinds; a command of another thread stays where a terminal's
        # Ctrl-C reaches it
        self._own_session = threading.current_thread() is threading.main_thread()
        deadline = time.monotonic() + timeout
        self._process = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            # On the main thread, its own process group: a kill reaches every
            # process it starts that stays in the group (such as the Buildx
            # plugin, if the docker CLI keeps it in its group), so none of
            # those keeps the pipes open
            start_new_session=self._own_session,
        )
        try:
            self._readers = [
                threading.Thread(
                    target=self._read, args=(stream, kept), daemon=True, name=name
                )
                for stream, kept, name in (
                    (self._process.stdout, self._stdout_lines, "build-stdout-reader"),
                    (self._process.stderr, self._stderr_lines, "build-stderr-reader"),
                )
            ]
            for reader in self._readers:
                reader.start()
            threading.Thread(
                target=self._watch,
                args=(deadline,),
                daemon=True,
                name="build-watchdog",
            ).start()
        except BaseException:
            # A thread that cannot be made or started, or an interrupt while
            # they are, leaves no command running
            self.close()
            raise

    def _read(self, stream, kept: List[str]) -> None:
        """Keep and queue each line of one pipe, then queue its end."""
        try:
            for line in iter(stream.readline, ""):
                kept.append(line)
                self._queue.put(line)
        finally:
            stream.close()
            self._queue.put(self._PIPE_ENDED)

    def _watch(self, deadline: float) -> None:
        """Run the watchdog, and leave ``lines`` nothing to wait for if it fails.

        ``lines`` waits for the exit code, and for the timeout's marker while a
        pipe is open. A watchdog that an error ends (a refused kill, when the
        command runs as another user) still gives both, once the command ended.
        """
        try:
            self._stop_at_the_timeout(deadline)
        except BaseException:
            self._exit_code = self._process.wait()
            self._join_readers()
            self._queue.put(self._TIMED_OUT)
            raise

    def _stop_at_the_timeout(self, deadline: float) -> None:
        """Stop the command, or the reading, when the timeout is reached."""
        try:
            self._exit_code = self._process.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            # Set before the kill: on the main thread the kill ends both
            # pipes (unless a process that left the group holds one), so the
            # consumer can see both ends before the timeout marker
            self._timed_out.set()
            self._kill_group()
            self._exit_code = self._process.wait()
            self._join_readers()
            self._queue.put(self._TIMED_OUT)
            return
        for reader in self._readers:
            reader.join(max(deadline - time.monotonic(), 0))
        if any(reader.is_alive() for reader in self._readers):
            # The command ended, but a process it started keeps a pipe open:
            # killing its group ends the pipe on the main thread; a process
            # the kill does not reach keeps it open
            self._timed_out.set()
            self._kill_group()
            self._join_readers()
            self._queue.put(self._TIMED_OUT)

    def _kill_group(self) -> None:
        """Kill the command, and its group's processes when it has a group."""
        # The command's process id is its group's id. Until the command was
        # waited for, the id is still the command's own (running, or exited
        # and not yet waited for). Once it was, a process that holds the id
        # means it was reused, and its group is not signalled; while no
        # process holds it, only processes of the build's own group can still
        # have it as their group's id, since a group's id is not given to a
        # new process while the group has members. Left open: a new group
        # whose leader, given the reused id, has already exited, and a reap
        # of the command (the watchdog waits for it), or a reuse of its id,
        # between these checks and the kill
        # A command in PANTHER's own process group has no group to kill
        if self._own_session and (
            self._process.returncode is None or not self._process_id_is_held()
        ):
            try:
                os.killpg(self._process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                # No process of the group is left; or the kill was refused:
                # on macOS when every process left has exited and was not yet
                # waited for, on Linux when a process of the group is one the
                # caller may not signal
                pass
        # Not Popen's own kill: it takes the lock of Popen's waits, which an
        # interrupt could leave held
        if self._process.returncode is None:
            try:
                os.kill(self._process.pid, signal.SIGKILL)
            except ProcessLookupError:
                # The watchdog waited for it meanwhile
                pass

    def _process_id_is_held(self) -> bool:
        """Return whether a process holds the command's process id."""
        try:
            os.kill(self._process.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # A process the caller may not signal holds it
            return True
        return True

    def _wait_for_the_end(self) -> int:
        """Wait until the watchdog has waited for the command.

        It is for a command whose output was read to its end: once the
        interpreter exits, no watchdog runs, and ``close`` can still be called.

        Returns:
            int: The command's exit code.
        """
        while self._exit_code is None:
            time.sleep(_END_CHECK_SECONDS)
        return self._exit_code

    def _next_item(self):
        """Wait for what a reader or the watchdog queues next, and return it."""
        while True:
            try:
                return self._queue.get(timeout=_SIGNAL_CHECK_SECONDS)
            except queue.Empty:
                continue

    def _join_readers(self) -> None:
        """Wait at most a second for the readers to read their pipes' ends."""
        deadline = time.monotonic() + _DRAIN_SECONDS
        for reader in self._readers:
            # A reader that could not start has nothing to wait for
            if reader.is_alive():
                reader.join(max(deadline - time.monotonic(), 0))

    def _take_output(self):
        """Return the stdout and stderr read so far, and keep no copy.

        It is called once the pipes have ended, or once the watchdog has
        killed the command, which on the main thread kills its group and so
        ends them. A process the kill does not reach (one that left the group,
        or any process the command started when the build was made off the
        main thread) can still add lines after it.
        """
        stdout = "".join(self._stdout_lines)
        stderr = "".join(self._stderr_lines)
        self._stdout_lines.clear()
        self._stderr_lines.clear()
        return stdout, stderr

    def _timeout(self) -> subprocess.TimeoutExpired:
        """Return the timeout, carrying the output read so far as text."""
        stdout, stderr = self._take_output()
        return subprocess.TimeoutExpired(
            self.cmd, self.timeout, output=stdout, stderr=stderr
        )

    def lines(self):
        """Yield each output line, with its line end, in the order it arrives.

        When the iteration stops early (an exception in the consumer, or the
        generator's ``close``), the command is closed (``close``).

        Yields:
            str: One line of stdout or stderr.

        Raises:
            subprocess.TimeoutExpired: When the command or its output outlasts
                the timeout; it carries the output read so far.
        """
        try:
            while self._pipes_ended < 2:
                item = self._next_item()
                if item is self._TIMED_OUT:
                    # The lines read before the timeout may still be queued
                    # behind the marker: relay them first
                    yield from self._drain()
                    raise self._timeout()
                if item is self._PIPE_ENDED:
                    self._pipes_ended += 1
                    continue
                yield item
            self.returncode = self._wait_for_the_end()
            if self._timed_out.is_set():
                raise self._timeout()
        finally:
            if self.returncode is None:
                self.close()

    def _drain(self):
        """Yield the lines still queued, until both pipes end or a second passes.

        Yields:
            str: One line of stdout or stderr.
        """
        deadline = time.monotonic() + _DRAIN_SECONDS
        while self._pipes_ended < 2:
            try:
                item = self._queue.get(timeout=max(deadline - time.monotonic(), 0))
            except queue.Empty:
                return
            if item is self._PIPE_ENDED:
                self._pipes_ended += 1
            elif item is not self._TIMED_OUT:
                yield item

    def close(self) -> None:
        """Kill the command and wait for it, if it is still running.

        A command that has ended and was waited for is left alone once its
        pipes were read to their ends or its readers have stopped, so a further
        call does nothing then. Otherwise the command is killed, with every
        process of its group when it has a group of its own (it was made on the
        main thread), the processes it started that are still in it included,
        and the readers get at most a second to read their pipes' ends, on each
        call. A further call while a reader still reads (a process the kill
        does not reach holds its pipe: one that left the group, or any process
        the command started when the build was made off the main thread) kills
        again, and sends the group kill only while the command's process id can
        still be its group's: no other process holds it.
        """
        if self._exit_code is None or (
            self._pipes_ended < 2 and any(reader.is_alive() for reader in self._readers)
        ):
            self._kill_group()
            self._exit_code = self._process.wait()
            self._join_readers()

    def discard_output(self) -> None:
        """Drop the output lines the build keeps and the lines still queued.

        Called once the build was closed: the exception of a build that failed
        or stopped early keeps the frame that holds the build, and so would
        keep its whole output. A process the kill does not reach (one that
        left the group, or any process the command started when the build was
        made off the main thread) and that still holds a pipe can add lines
        after it.
        """
        self._stdout_lines.clear()
        self._stderr_lines.clear()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def result(self) -> subprocess.CompletedProcess:
        """Return the ended command's exit code and its whole output.

        Returns:
            subprocess.CompletedProcess: The command, its exit code, and its
            stdout and stderr as text.
        """
        stdout, stderr = self._take_output()
        return subprocess.CompletedProcess(self.cmd, self.returncode, stdout, stderr)


def _masked_build_args(command: List[str]) -> List[str]:
    """Return a command with its secrets masked, those of ``--build-arg`` by name.

    The argument after ``--build-arg`` is ``NAME=value``; a sensitive NAME's
    value becomes its placeholder, as ``mask_sensitive`` gives it. In every
    other argument ``mask_addresses`` masks the addresses.

    Args:
        command: The command, one argument per item.

    Returns:
        A copy of the command, for a log line.
    """
    masked = [mask_addresses(argument) for argument in command]
    for index in range(1, len(masked)):
        if masked[index - 1] != "--build-arg":
            continue
        name, separator, _ = masked[index].partition("=")
        placeholder = sensitive_placeholder(name)
        if separator and placeholder:
            masked[index] = f"{name}={placeholder}"
    return masked


def usable_docker_host(value: Any) -> Optional[str]:
    """Return a ``docker_host_override`` value when it names a Docker server.

    Args:
        value: The value, of any type.

    Returns:
        The value as given, or None when it is not text or is blank.
    """
    return value if isinstance(value, str) and value.strip() else None


def named_docker_host(global_config: Any) -> Optional[str]:
    """Return the Docker server a configuration names.

    Args:
        global_config: A loaded global configuration, or None.

    Returns:
        Its ``docker.docker_host_override``, or None when it has no docker
        section, no such key, or a value that names no server.
    """
    section = getattr(global_config, "docker", None)
    return usable_docker_host(getattr(section, "docker_host_override", None))


class DockerBuilder(LoggerMixin, ErrorHandlerMixin):
    """Manage Docker operations with singleton pattern.

    A singleton Docker management system that provides comprehensive Docker operations
    including image building, container management, and network configuration. Implements
    cross-platform builds and resilient fallback mechanisms.

    The singleton pattern ensures one Docker client connection at a time per
    application, which ``follow_docker_host`` moves to another server, a shared
    list of local images across components, and consistent configuration.

    Attributes:
        _instance: Singleton instance holder
        _instance_lock: Held while the instance is created, built or updated
        MAX_TAG_LENGTH: Maximum Docker tag length (100 chars)
        client: Docker client connection
        image_cache: Docker image cache manager
        docker_logger: Docker output parser for build logs

    Examples:
        Basic usage::

            # All return same singleton instance
            builder = DockerBuilder()
            builder_alt = DockerBuilder.get_instance()

            # Build image with configuration
            tag = builder.build_image(
                impl_name="my_service",
                version="v1.0",
                dockerfile_path=Path("Dockerfile"),
                context_path=Path("."),
                config={"build_mode": "release"}
            )

        Cross-platform builds::

            # Automatic buildx for cross-platform
            builder.global_config.docker.multi_platform = True
            tag = builder.build_image(...)  # Uses buildx automatically

    Requires:
        - Docker daemon running and accessible
        - docker Python package available
        - Build context directory must exist
        - Docker Buildx 0.17.0 or later for a Buildx build, which passes
          ``--debug``

    Ensures:
        - One Docker client connection at a time maintained
        - Graceful fallback if Docker unavailable
        - Thread-safe singleton access

    Complexity: O(1) for image lookups, O(n) for builds where n is context size
    Concurrency: Thread-safe singleton, operations may block on Docker I/O
    """

    _instance = None
    _instance_lock = threading.Lock()
    MAX_TAG_LENGTH = 100  # Maximum Docker tag length (leave room for registry prefix)
    _session_built_tags: Set[str] = set()
    _session_built_tags_lock = threading.Lock()
    # The server the last configuration followed names, and the DOCKER_HOST
    # found before the first one that named any (None: it was not set). Not set
    # in __init__: a build that runs again after one that raised keeps both.
    _host_override: Optional[str] = None
    _docker_host_before_override: Optional[str] = None
    # Whether a failed contact is logged at DEBUG (see quiet_contact)
    _contact_is_quiet = False

    def __new__(cls, *args, **kwargs):
        """Create or return the singleton instance (thread-safe).

        If an instance already exists, returns it regardless of parameters;
        ``__init__`` then updates it. The instance is read into a local and
        returned from it, so a reset_singleton() that lands just before the
        return cannot make the call return None.
        """
        instance = cls._instance
        if instance is None:
            with cls._instance_lock:
                instance = cls._instance
                if instance is None:
                    instance = super().__new__(cls)
                    cls._instance = instance
        return instance

    def __init__(
        self,
        build_log_file: bool = True,
        global_config: Optional["GlobalConfig"] = None,
        experiment_context: Optional[Union["ExperimentManager", "ITestCase"]] = None,
    ):
        """Initialize DockerBuilder singleton with configuration options.

        Creates or updates the singleton DockerBuilder instance with Docker daemon
        connection, image cache, and logging setup. Subsequent calls update
        existing instance parameters rather than creating new instances.

        Args:
            build_log_file: Enable Docker build log file creation when the
                instance is built. Logs saved to experiment-specific directories
                when experiment_context provided. A later call does not read it:
                the instance then follows the
                global_config.docker.log_docker_image_build that call gives, and
                keeps its setting when it gives no global config.
            global_config: Global configuration object containing Docker settings
                including buildx preferences, platform targets, and build modes.
                Its docker.docker_host_override names the server to connect to
                when the instance is built; a later call does not read it (see
                ``follow_docker_host``).
            experiment_context: Experiment context for organizing build logs in
                test-specific directory structures.

        Raises:
            Exception: Any error of the build other than a Docker connection
                failure, which is logged and leaves the builder in cache-only
                mode. The next call builds again.

        Examples:
            Basic initialization::

                builder = DockerBuilder()  # Uses defaults

            With configuration::

                builder = DockerBuilder(
                    build_log_file=True,
                    global_config=config_obj
                )

        Note:
            Configuration parameters update existing singleton instance on subsequent calls.
            A call made while the first build runs waits for it to finish, and a
            build that raised is run again by the next call, which closes the
            Docker client the failed build left.
            Docker daemon unavailability triggers cache-only mode for resilient operation.
        """
        with self.__class__._instance_lock:
            # Allow parameter updates once this object's own build has
            # finished. The mark is the object's, not the class's: a caller
            # that got this object before a reset_singleton() dropped it, and
            # waited here for its build, then updates it as any later caller
            # does, instead of building it a second time.
            if getattr(self, "_built", False):
                # Update parameters on existing instance
                updated_params = []

                self.update_parameters(
                    global_config, experiment_context, updated_params
                )

                if updated_params:
                    self.logger.debug(
                        f"Updated DockerBuilder parameters: {', '.join(updated_params)}"
                    )
                else:
                    self.logger.debug("DockerBuilder parameters unchanged.")
                return

            # First-time initialization
            super().__init__()
            self._docker_registry: Optional[DockerRegistry] = None
            # Initialize with docker_operations feature for specialized logging
            self.__init_logger__("docker_operations")
            with DockerBuilder._session_built_tags_lock:
                DockerBuilder._session_built_tags = set()
            self.logger.info("Initializing DockerBuilder singleton instance")

            self.plugins_dir = None
            self.build_log_file = build_log_file
            # A build that raised after it connected left its client open
            leftover_client = getattr(self, "client", None)
            if leftover_client is not None:
                try:
                    leftover_client.close()
                except Exception as e:
                    self.logger.debug(
                        "Could not close the failed build's Docker client: %s", e
                    )
            self.client = None
            self.global_config = global_config
            self.experiment_context = experiment_context

            # Platform detection cache (populated lazily on first access)
            self._cached_host_platform: Optional[str] = None
            self._cached_target_platform: Optional[str] = None
            self._cached_buildx_available: Optional[bool] = None
            self._platform_detection_logged: bool = False

            # Initialize Docker image cache with platform-aware caching
            target_platform = self.get_target_platform()
            self.image_cache = DockerImageCache(
                cache_ttl=300,  # 5 minutes TTL
                target_platform=target_platform,
            )

            self.docker_logger = DockerOutputParser()

            try:
                os.environ["DOCKER_BUILDKIT"] = "1"
                os.environ["COMPOSE_DOCKER_CLI_BUILD"] = "1"
                os.environ["DOCKER_PY_VERBOSE"] = (
                    "1"  # Enable verbose logging for Docker SDK
                )
                logging.getLogger("docker").setLevel(logging.DEBUG)
                logging.getLogger("requests").setLevel(
                    logging.DEBUG
                )  # Reduce noise from requests library
                connected = self._connect_to_docker(
                    named_docker_host(self.global_config), first_build=True
                )

                if connected and self.client and not self.config_forces_builds():
                    # Log image cache statistics
                    cache_stats = self.image_cache.get_cache_stats()
                    self.logger.info(
                        f"Docker image cache initialized: {cache_stats['total_images']} images, "
                        f"fresh={cache_stats['cache_fresh']}"
                    )
            except DockerException as e:
                self._tell_failed_contact(e)

            # Last: a caller that sees the mark sees every attribute above.
            self._built = True

    @classmethod
    def is_built(cls) -> bool:
        """Return whether a built instance exists, without building one."""
        return getattr(cls._instance, "_built", False)

    @classmethod
    @contextlib.contextmanager
    def quiet_contact(cls) -> Iterator[None]:
        """Log a failed contact with the Docker server at DEBUG in the block.

        For a caller that knows a configuration about to be loaded names
        another server: the one contacted first is then not the one used. A
        builder built in the block is built whichever of ``CONTACT_ERRORS``
        that contact ends in. The block holds for the whole process: a contact
        that another thread makes meanwhile is as quiet.

        Yields:
            None.
        """
        earlier = cls._contact_is_quiet
        cls._contact_is_quiet = True
        try:
            yield
        finally:
            cls._contact_is_quiet = earlier

    def _tell_failed_contact(self, error: Exception) -> None:
        """Log that the Docker server did not answer, and what to check.

        Args:
            error: What the contact raised.
        """
        quiet = self.__class__._contact_is_quiet
        tell_error = self.logger.debug if quiet else self.logger.error
        tell_warning = self.logger.debug if quiet else self.logger.warning
        if self._host_override is None:
            tell_error(
                "Failed to connect to Docker daemon: %s, check your DOCKER_HOST",
                error,
            )
        else:
            tell_error(
                "Failed to connect to Docker daemon: %s, "
                "check docker.docker_host_override",
                error,
            )
        # The image cache is there for resilient operations
        tell_warning("Docker daemon unavailable, running in cache-only mode")

    def _drop_client(self) -> None:
        """Close the Docker client, if there is one, and go on without any."""
        if self.client is not None:
            try:
                self.client.close()
            except Exception as e:
                self.logger.debug("Could not close the Docker client: %s", e)
        self.client = None
        self.image_cache.set_docker_client(None)

    def _connect_to_docker(
        self, host: Optional[str], first_build: bool = False
    ) -> bool:
        """Connect the client to a named Docker server, or to the usual one.

        DOCKER_HOST is set to the server, for the docker commands PANTHER
        starts too, and stays so when the server does not answer. An address
        the environment cannot hold is a failed contact too, and leaves
        DOCKER_HOST as it was. The value found before the first named server is
        kept, and put back when no server is named any more. A failed contact
        that is logged here leaves no client, also when only the ping failed.
        The caller holds ``_instance_lock``.

        Args:
            host: The server a configuration names, or None for the usual one:
                DOCKER_HOST, else the current docker context's.
            first_build: Whether ``__init__`` asks, which handles a usual
                server's failure itself.

        Returns:
            True once connected; False when the contact failed, which is logged.

        Raises:
            Exception: What the contact raised, when it is the first build's
                with the usual server. In a ``quiet_contact`` block, only what
                is not one of ``CONTACT_ERRORS``.
        """
        if host is not None and self._host_override is None:
            self._docker_host_before_override = os.environ.get("DOCKER_HOST")
        elif host is None and self._host_override is not None:
            if self._docker_host_before_override is None:
                os.environ.pop("DOCKER_HOST", None)
            else:
                os.environ["DOCKER_HOST"] = self._docker_host_before_override
        self._host_override = host
        try:
            _ensure_docker_host(explicit=host)
            self.client = docker.from_env()
            self.client.ping()
        except Exception as e:
            quiet = self._contact_is_quiet and isinstance(e, CONTACT_ERRORS)
            if first_build and host is None and not quiet:
                # The client stays: this server may answer a later ping
                raise
            self._drop_client()
            self._tell_failed_contact(e)
            return False
        if host is None:
            self.logger.info("Connected to Docker daemon successfully.")
        else:
            self.logger.info(
                "Connected to the Docker daemon docker.docker_host_override names."
            )
        self.logger.debug("Detected host platform: %s", self._get_host_platform())

        if self.client:
            self.image_cache.set_docker_client(self.client)
        return True

    def follow_docker_host(self, global_config: Any) -> None:
        """Move the connection to the Docker server a loaded configuration names.

        With ``docker.docker_host_override`` the client connects to that
        server; without it, to the server used before a configuration named
        one. Nothing happens when that server is the one in use already,
        except that one that left no client, since it did not answer, is tried
        once more: a Docker started after PANTHER is then used. A
        change of server closes the client and forgets which images were built
        in this session, since the new server does not have them. A server
        that does not answer is logged, at DEBUG when it is the usual one tried
        once more, and leaves the builder in cache-only mode. The lock is held
        while it connects, which takes up to a minute with a server that takes
        the contact and stays silent. The configuration itself is not stored.

        Args:
            global_config: The configuration to follow; None changes nothing.
        """
        if global_config is None:
            return
        host = named_docker_host(global_config)
        with self.__class__._instance_lock:
            same_server = host == self._host_override
            if same_server and self.client is not None:
                return
            self._drop_client()
            if not same_server:
                with DockerBuilder._session_built_tags_lock:
                    DockerBuilder._session_built_tags = set()
            # The usual server's failure was told when it was first contacted
            told_before = same_server and host is None
            with self.quiet_contact() if told_before else contextlib.nullcontext():
                self._connect_to_docker(host)

    def config_forces_builds(
        self, resolved_docker: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Return whether an image named after a plain build is built again.

        It is when ``force_build_docker_image`` or ``no_docker_cache`` is set, in
        the stored global config or for the service, and when no global config is
        stored. A service's image and its base image are then built once in a run:
        their callers ask ``was_built_this_session`` too.

        An image named after the target platform does not ask this: only
        ``force_build_docker_image`` builds that one again. While this is true of
        the global config, a built image is not listed in the Docker registry.

        Args:
            resolved_docker: The service's resolved Docker config, for the image
                of a service.
        """
        docker_config = getattr(self.global_config, "docker", None)
        if docker_config is None:
            return True
        service_config = resolved_docker or {}
        return any(
            getattr(docker_config, setting, False) or service_config.get(setting)
            for setting in ("force_build_docker_image", "no_docker_cache")
        )

    @property
    def docker_registry(self) -> DockerRegistry:
        """The list of the images PANTHER built, loaded when first asked for."""
        if self._docker_registry is None:
            self._docker_registry = DockerRegistry()
        return self._docker_registry

    def _register_built_image(
        self,
        image_id: str,
        image_tag: str,
        build_time_seconds: float,
        experiment_id: Optional[str] = None,
    ) -> None:
        """List a built image in the Docker registry, for ``panther admin docker``.

        Nothing is listed while ``config_forces_builds()`` is true. A registry
        that cannot be made leaves the build's outcome as it was, with a WARNING.

        Args:
            image_id: The image's id.
            image_tag: The name the build gave it.
            build_time_seconds: How long the build took.
            experiment_id: The experiment the image was built for, if any.
        """
        if self.config_forces_builds():
            return

        try:
            if self._docker_registry is None:
                stats = self.docker_registry.get_registry_stats()
                self.logger.info(
                    f"Docker registry loaded with {stats['total_resources']} resources"
                )
            self.docker_registry.register_resource(
                DockerResource(
                    resource_id=image_id,
                    resource_type=DockerResourceType.IMAGE,
                    name=image_tag,
                    created_at=datetime.now().isoformat(),
                    tags={"panther": "true"},
                    metadata={
                        "size_bytes": self._get_image_size(image_id),
                        "build_time_seconds": build_time_seconds,
                    },
                    experiment_id=experiment_id,
                )
            )
        except Exception as e:
            self.logger.warning(
                "Could not list the image '%s' in the Docker registry: %s", image_tag, e
            )

    def _get_image_size(self, image_id: str) -> int:
        """Return a Docker image's size in bytes, or 0 when it cannot be read.

        Args:
            image_id: The image's id.
        """
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", image_id, "--format", "{{.Size}}"],
                capture_output=True,
                text=True,
            )
            return int(result.stdout.strip()) if result.returncode == 0 else 0
        except Exception as e:
            self.logger.warning(f"Failed to get image info: {e}")
            return 0

    def update_parameters(
        self,
        global_config: Optional["GlobalConfig"],
        experiment_context: Optional[Union["ExperimentManager", "ITestCase"]],
        updated_params: List[str],
    ):
        """Update singleton configuration parameters if they have changed.

        Args:
            global_config: Global configuration to store, or None to keep the
                stored one. Its docker.log_docker_image_build decides whether
                builds write log files.
            experiment_context: Experiment context to store, or None to keep
                the stored one.
            updated_params: List that gets one entry per parameter changed.
        """
        if global_config and hasattr(global_config, "docker"):
            build_log_file = getattr(
                global_config.docker, "log_docker_image_build", self.build_log_file
            )
            if self.build_log_file != build_log_file:
                self.build_log_file = build_log_file
                updated_params.append(f"build_log_file={build_log_file}")
        if global_config and getattr(self, "global_config", None) != global_config:
            self.global_config = global_config
            # Invalidate target platform cache since config override may have changed
            self._cached_target_platform = None
            self._platform_detection_logged = False
            self._update_cache_platform()
            updated_params.append("global_config=<updated>")
        if (
            experiment_context is not None
            and getattr(self, "experiment_context", None) != experiment_context
        ):
            self.experiment_context = experiment_context
            updated_params.append("experiment_context=<updated>")

    def is_docker_available(self) -> bool:
        """Check if Docker daemon is available and responsive.

        Returns:
            bool: True if Docker is available, False otherwise
        """
        if self.client is None:
            return False

        try:
            self.client.ping()
            return True
        except DockerException:
            return False

    def _get_build_log_path(self, image_tag: str) -> str:
        """Generate appropriate log path for Docker build logs.

        When experiment context is available, logs are placed in test-specific directories:
        1. {test_experiment_dir}/docker_builds/{safe_image_tag}.log (preferred)
        2. {experiment_dir}/{test_name}/docker_builds/{safe_image_tag}.log
        3. {experiment_dir}/docker_builds/{safe_image_tag}.log (fallback)

        This ensures each test case has its own build logs, preventing overwrites.

        Args:
            image_tag: The Docker image tag to generate log path for

        Returns:
            str: Full path to the log file
        """
        safe_tag = image_tag.replace(":", "_").replace("/", "_")
        log_filename = f"{safe_tag}.log"

        if (
            self.experiment_context
            and hasattr(self.experiment_context, "experiment_dir")
            and self.experiment_context.experiment_dir
        ):
            # Determine base directory for logs
            base_dir = self.experiment_context.experiment_dir

            # Use test-specific directory if test context is available
            if (
                hasattr(self.experiment_context, "test_experiment_dir")
                and self.experiment_context.test_experiment_dir
            ):
                base_dir = self.experiment_context.test_experiment_dir
                self.logger.debug("Using test-specific directory for Docker logs")
            elif (
                hasattr(self.experiment_context, "test_name")
                and self.experiment_context.test_name
            ):
                # Create test-specific subdirectory if we have test name but not test_experiment_dir
                base_dir = (
                    self.experiment_context.experiment_dir
                    / self.experiment_context.test_name
                )
                self.logger.debug("Creating test-specific directory: %s", base_dir)

            # Create docker_builds subdirectory
            docker_logs_dir = base_dir / "docker_builds"
            docker_logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = str(docker_logs_dir / log_filename)
            self.logger.debug(
                "Docker build log will be written to test-specific output: %s", log_path
            )
            return log_path
        else:
            # Fallback to current behavior (current working directory)
            self.logger.debug(
                "No experiment context available, using current directory for build log: %s",
                log_filename,
            )
            return log_filename

    def get_target_platform(self) -> str:
        """Detect the appropriate Docker platform based on the current architecture.

        Respects the target_platform configuration override if specified.
        Results are cached per singleton lifetime; cache is invalidated when
        global_config changes via update_parameters().

        Returns:
            str: Docker platform string (e.g., 'linux/amd64', 'linux/arm64')
        """
        if self._cached_target_platform is not None:
            return self._cached_target_platform

        # Check for configuration override first
        if (
            hasattr(self, "global_config")
            and self.global_config
            and hasattr(self.global_config, "docker")
            and self.global_config.docker.target_platform
        ):
            target_platform = self.global_config.docker.target_platform
            self.logger.debug(
                "Using configured target platform override: %s", target_platform
            )
            self._cached_target_platform = target_platform
            return target_platform

        # Detect host architecture and map to appropriate Docker platform
        machine = platform.machine().lower()
        if machine in ["arm64", "aarch64"]:
            if not self._check_buildx_available():
                if not self._platform_detection_logged:
                    self.logger.warning(
                        "ARM64 architecture detected but Docker Buildx is not available. "
                        "Cross-platform builds may fail without Buildx support. "
                        "Set use_buildx: true to enable buildx for ARM64 builds."
                    )
                    self.logger.warning(
                        "Detected ARM64 architecture '%s' -> using native platform: %s BUT expected errors may occur due to lack of support in some tools (picoTLS, z3, ivy) - set target_platform override if you want to force a different platform",
                        machine,
                        "linux/arm64",
                    )
                    self._platform_detection_logged = True
                docker_platform = "linux/arm64"
            else:
                if not self._platform_detection_logged:
                    self.logger.info(
                        "ARM64 architecture detected with Buildx available -> using linux/amd64 for cross-platform builds"
                    )
                    self._platform_detection_logged = True
                docker_platform = "linux/amd64"
        elif machine in ["x86_64", "amd64"]:
            docker_platform = "linux/amd64"
        else:
            # Default to amd64 for unknown architectures
            docker_platform = "linux/amd64"
            self.logger.warning(
                "Unknown architecture '%s', defaulting to %s", machine, docker_platform
            )

        self.logger.debug(
            "Detected host architecture: %s -> Docker platform: %s",
            machine,
            docker_platform,
        )

        self._cached_target_platform = docker_platform
        return docker_platform

    def _check_buildx_available(self) -> bool:
        """Check if Docker Buildx is available on the system.

        Results are cached per singleton lifetime to avoid repeated subprocess calls.
        A read that fails (any OSError) or times out counts as unavailable.

        Returns:
            bool: True if buildx is available, False otherwise
        """
        if self._cached_buildx_available is not None:
            return self._cached_buildx_available

        try:
            result = subprocess.run(
                ["docker", "buildx", "version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                self.logger.debug(
                    "Docker Buildx is available: %s", result.stdout.strip()
                )
                self._cached_buildx_available = True
            else:
                self.logger.warning("Docker Buildx not available: %s", result.stderr)
                self._cached_buildx_available = False
        except (
            subprocess.TimeoutExpired,
            subprocess.CalledProcessError,
            OSError,
        ) as e:
            self.logger.warning("Failed to check Docker Buildx availability: %s", e)
            self._cached_buildx_available = False

        return self._cached_buildx_available

    def _check_buildx_minimum_version(
        self, impl_name: str, dockerfile_path: Path
    ) -> None:
        """Stop a Buildx build when the installed Buildx is older than 0.17.0.

        Buildx builds run ``docker buildx build --debug``, which Buildx accepts
        from ``BUILDX_MINIMUM_VERSION`` on. The version is read from
        ``docker buildx version``. Only a release is compared: N.N.N, or
        Docker Desktop's N.N.N-desktop.N. A version that cannot be compared
        leaves the build to Buildx: a read that fails or times out, output
        with no version number, the ``v0.0.0+unknown`` placeholder of a Buildx
        built without a version, and any other suffix after N.N.N, such as a
        development build's git-describe version (``v0.16.2-23-gabcdef0``,
        ``v0.16.0-rc1-30-gabcdef0``), a release candidate (``v0.16.2-rc1``), a
        Go pseudo-version (``v0.16.3-0.20240801123456-abcdef123456``) or a
        distro revision (``0.16.2-1-gentoo``).

        Args:
            impl_name: The name of the implementation being built.
            dockerfile_path: The path to its Dockerfile.

        Raises:
            DockerBuildException: If the installed Buildx is older than
                ``BUILDX_MINIMUM_VERSION``.
        """
        try:
            result = subprocess.run(
                ["docker", "buildx", "version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            self.logger.debug("Could not read the Docker Buildx version: %s", e)
            return

        output = result.stdout if isinstance(result.stdout, str) else ""
        match = re.search(r"(\d+)\.(\d+)\.(\d+)(\S*)", output)
        if result.returncode != 0 or match is None:
            self.logger.debug("No Docker Buildx version in: %r", output)
            return

        installed = tuple(int(part) for part in match.groups()[:3])
        # A placeholder, or any suffix but Docker Desktop's '-desktop.N' (a
        # development build, a release candidate, a Go pseudo-version, a distro
        # revision), is no release PANTHER can compare
        release_suffix = re.fullmatch(r"(-desktop\.\d+)?", match.group(4))
        if installed == (0, 0, 0) or release_suffix is None:
            self.logger.debug("No comparable Docker Buildx version in: %r", output)
            return
        if installed >= BUILDX_MINIMUM_VERSION:
            return

        minimum = ".".join(str(part) for part in BUILDX_MINIMUM_VERSION)
        found = ".".join(match.groups()[:3])
        raise DockerBuildException(
            message=(
                f"Docker Buildx {found} is older than {minimum}, the oldest version "
                f"PANTHER's Buildx builds support (they run 'docker buildx build "
                f"--debug'). Upgrade Docker Buildx to {minimum} or later."
            ),
            image_name=impl_name,
            dockerfile=str(dockerfile_path),
            build_error=f"Docker Buildx {found} is older than {minimum}",
        )

    def _ensure_buildx_context(self, builder_name: str = "default") -> bool:
        """Ensure Docker context is properly configured for Buildx operations.

        Args:
            builder_name: The builder name to test compatibility with

        Returns:
            bool: True if context is ready, False otherwise
        """
        try:
            # Check current context
            result = subprocess.run(
                ["docker", "context", "show"],
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode == 0:
                current_context = result.stdout.strip()
                self.logger.debug(f"Current Docker context: {current_context}")

                # Test if the specific builder works with current context
                # This mimics the actual validation that BuildX does internally
                test_result = subprocess.run(
                    ["docker", "buildx", "inspect", builder_name],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )

                if test_result.returncode == 0:
                    self.logger.debug(
                        f"Builder '{builder_name}' is compatible with context '{current_context}'"
                    )
                    return True
                else:
                    self.logger.warning(
                        f"Builder '{builder_name}' not compatible with context '{current_context}': {test_result.stderr}"
                    )

                    # Try to switch to default context and test again
                    self.logger.info(
                        "Attempting to switch to default context for Buildx compatibility"
                    )
                    switch_result = subprocess.run(
                        ["docker", "context", "use", "default"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )

                    if switch_result.returncode == 0:
                        self.logger.info("Successfully switched to default context")

                        # Test builder again with default context
                        retest_result = subprocess.run(
                            ["docker", "buildx", "inspect", builder_name],
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )

                        if retest_result.returncode == 0:
                            self.logger.info(
                                f"Builder '{builder_name}' is now compatible with default context"
                            )
                            return True
                        else:
                            self.logger.error(
                                f"Builder '{builder_name}' still not compatible with default context: {retest_result.stderr}"
                            )
                            return False
                    else:
                        self.logger.error(
                            f"Failed to switch to default context: {switch_result.stderr}"
                        )
                        return False
            else:
                self.logger.warning(
                    f"Failed to get current Docker context: {result.stderr}"
                )
                return False

        except (
            subprocess.TimeoutExpired,
            subprocess.CalledProcessError,
            FileNotFoundError,
        ) as e:
            self.logger.warning(f"Error ensuring Buildx context: {e}")
            return False

    def _setup_buildx_builder(self, builder_name: str) -> bool:
        """Setup and ensure the buildx builder instance is ready.

        Args:
            builder_name: Name of the buildx builder instance

        Returns:
            bool: True if builder is ready, False otherwise
        """
        try:
            # Check if builder already exists
            result = subprocess.run(
                ["docker", "buildx", "inspect", builder_name],
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode == 0:
                self.logger.debug("Buildx builder '%s' already exists", builder_name)
                return True

            # Create new builder if it doesn't exist
            self.logger.info("Creating buildx builder: %s", builder_name)
            result = subprocess.run(
                ["docker", "buildx", "create", "--name", builder_name, "--use"],
                capture_output=True,
                text=True,
                timeout=30,
            )

            if result.returncode == 0:
                self.logger.info(
                    "Successfully created buildx builder: %s", builder_name
                )
                return True
            else:
                self.logger.error("Failed to create buildx builder: %s", result.stderr)
                return False

        except (
            subprocess.TimeoutExpired,
            subprocess.CalledProcessError,
            FileNotFoundError,
        ) as e:
            self.logger.error(
                "Error setting up buildx builder '%s': %s", builder_name, e
            )
            return False

    def _should_use_buildx(self, dockerfile_path: Optional[Path] = None) -> bool:
        """Determine if Docker Buildx should be used for the build.

        Args:
            dockerfile_path: The Dockerfile to build. When None, the platforms
                and the settings alone decide.

        Returns:
            bool: True if buildx should be used, False otherwise
        """
        # Use buildx for cross-platform builds (when host != target platform)
        host_platform = self._get_host_platform()
        is_cross_platform = host_platform != self.get_target_platform()

        # Check if buildx is available on system first
        if not self._check_buildx_available():
            self.logger.info(
                "Buildx not available on system, falling back to regular Docker build"
            )
            if is_cross_platform:
                self.logger.warning(
                    "Cross-platform build requested but buildx is unavailable; build may fail."
                )
            return False

        # Check if Dockerfile requires BuildKit features (HIGHEST PRIORITY)
        if dockerfile_path and self._dockerfile_requires_buildkit(dockerfile_path):
            self.logger.info(
                "Dockerfile contains BuildKit-specific features, forcing buildx usage"
            )
            return True

        # Check if buildx is explicitly disabled in configuration
        # This now respects use_buildx=false even for cross-platform builds
        if (
            hasattr(self, "global_config")
            and self.global_config
            and hasattr(self.global_config, "docker")
            and not self.global_config.docker.use_buildx
        ):
            if is_cross_platform:
                self.logger.warning(
                    "Buildx disabled via config but cross-platform build detected (%s -> %s). "
                    "Build may fail without QEMU/emulation support. "
                    "Set use_buildx: true to enable buildx for cross-platform builds.",
                    host_platform,
                    self.get_target_platform(),
                )
            self.logger.debug(
                "Buildx disabled in configuration, using regular Docker build"
            )
            return False

        # If multi-platform builds are enabled, always use buildx
        if (
            hasattr(self, "global_config")
            and self.global_config
            and hasattr(self.global_config, "docker")
            and self.global_config.docker.multi_platform
        ):
            self.logger.debug("Multi-platform builds enabled, using buildx")
            return True

        if is_cross_platform:
            self.logger.info(
                "Cross-platform build detected (%s -> %s), using buildx (required)",
                host_platform,
                self.get_target_platform(),
            )
            return True

        # For same-platform builds, buildx can still be beneficial on some systems
        # But default to regular Docker build for maximum compatibility
        self.logger.debug(
            "Same-platform build (%s), using regular Docker build for compatibility",
            self.get_target_platform(),
        )
        return False

    def _get_host_platform(self) -> str:
        """Get the host platform without configuration overrides.

        Results are cached per singleton lifetime since host platform never changes.

        Returns:
            str: Host platform string (e.g., 'linux/amd64', 'linux/arm64')
        """
        if self._cached_host_platform is not None:
            return self._cached_host_platform
        machine = platform.machine().lower()
        self._cached_host_platform = (
            "linux/arm64" if machine in ["arm64", "aarch64"] else "linux/amd64"
        )
        return self._cached_host_platform

    def get_effective_build_platform(
        self, dockerfile_path: Optional[Path] = None
    ) -> str:
        """Get the platform that will actually be built.

        When buildx is enabled, cross-platform builds are possible, so return target platform.
        When buildx is disabled, standard Docker builds for native platform only,
        so return host platform regardless of target platform setting.

        Args:
            dockerfile_path: The Dockerfile to build, since one that needs
                BuildKit is built with buildx even when that is disabled. When
                None, the platforms and the settings alone decide.

        Returns:
            str: Effective build platform (e.g., 'linux/amd64', 'linux/arm64')
        """
        if self._should_use_buildx(dockerfile_path):
            # Buildx enabled - can cross-compile, use target platform
            return self.get_target_platform()
        else:
            # Buildx disabled - standard Docker builds for native platform only
            host_platform = self._get_host_platform()
            target_platform = self.get_target_platform()
            if host_platform != target_platform:
                self.logger.warning(
                    "Buildx disabled: building for native platform %s instead of target %s. "
                    "Set use_buildx: true to enable cross-platform builds.",
                    host_platform,
                    target_platform,
                )
            return host_platform

    def _dockerfile_requires_buildkit(self, dockerfile_path: Path) -> bool:
        """Check if Dockerfile contains BuildKit-specific features.

        Analyzes Dockerfile content to detect syntax that requires BuildKit/BuildX:
        - RUN --mount (cache mounts, bind mounts, secret mounts)
        - RUN --network (network access control)
        - RUN --security (security sandbox control)
        - COPY --link (independent layer copying)
        - ARG with BUILDPLATFORM, TARGETPLATFORM (automatic platform args)

        Args:
            dockerfile_path: Path to the Dockerfile to analyze

        Returns:
            bool: True if BuildKit features detected, False otherwise
        """
        try:
            if not dockerfile_path.exists():
                self.logger.warning(f"Dockerfile not found: {dockerfile_path}")
                return False

            with open(dockerfile_path, "r", encoding="utf-8") as f:
                content = f.read()

            # BuildKit-specific patterns that require BuildX
            buildkit_patterns = [
                r"RUN\s+--mount\s*=",  # RUN --mount=type=cache,target=...
                r"RUN\s+--network\s*=",  # RUN --network=none
                r"RUN\s+--security\s*=",  # RUN --security=insecure
                r"COPY\s+--link\s+",  # COPY --link
                r"RUN.*--mount.*type\s*=",  # Various mount types
            ]

            for pattern in buildkit_patterns:
                if re.search(pattern, content, re.IGNORECASE | re.MULTILINE):
                    self.logger.debug(
                        f"BuildKit feature detected in {dockerfile_path}: pattern '{pattern}'"
                    )
                    return True

            # Check for BuildKit automatic platform arguments usage
            # These work best with BuildX which provides them automatically
            platform_args = [
                "BUILDPLATFORM",
                "TARGETPLATFORM",
                "TARGETOS",
                "TARGETARCH",
                "BUILDOS",
                "BUILDARCH",
            ]
            for arg in platform_args:
                # Look for ARG declarations or variable usage
                if re.search(
                    rf"ARG\s+{arg}|{{{arg}}}|\${{{arg}}}", content, re.IGNORECASE
                ):
                    self.logger.debug(
                        f"BuildKit platform argument detected in {dockerfile_path}: {arg}"
                    )
                    return True

            self.logger.debug(f"No BuildKit features detected in {dockerfile_path}")
            return False

        except (OSError, UnicodeDecodeError) as e:
            self.logger.error(f"Error reading Dockerfile {dockerfile_path}: {e}")
            # If we can't read the file, assume it doesn't need BuildKit
            return False

    def validate_build_mode_for_architecture(self, build_mode: str) -> str:
        """Validate BUILD_MODE compatibility with host architecture.

        Advanced build modes (rel-lto, debug-asan, release-static-pgo) require x86 architecture.
        Non-x86 architectures fall back to empty BUILD_MODE for compatibility.

        Args:
            build_mode: The requested build mode

        Returns:
            str: Validated build mode (empty string if incompatible with architecture)
        """
        if not build_mode:
            return build_mode

        self.logger.debug(
            "Validating BUILD_MODE='%s' for current architecture '%s'",
            build_mode,
            platform.machine(),
        )

        # Check if we're on x86 architecture
        machine = platform.machine().lower()
        is_x86 = machine in ["x86_64", "amd64", "x86", "i386", "i686"]

        advanced_modes = ["rel-lto", "debug-asan", "release-static-pgo"]

        if build_mode in advanced_modes and not is_x86:
            self.logger.warning(
                "BUILD_MODE='%s' requires x86 architecture but detected '%s'. "
                "Falling back to default build mode for compatibility.",
                build_mode,
                machine,
            )
            return ""  # Fall back to default/legacy build

        return build_mode

    def _get_cache_key_suffix(self) -> str:
        """Generate cache key suffix based on target platform for cache isolation.

        This ensures that builds for different platforms (e.g., linux/amd64, linux/arm64)
        use separate cache directories, preventing architecture conflicts.

        Returns:
            str: Cache key suffix (e.g., '-linux-amd64', '-linux-arm64')
        """
        platform = self.get_target_platform().replace("/", "-")
        return f"-{platform}"

    def _get_cache_from(self) -> Optional[str]:
        """Return the configured build cache source, ``docker.cache_from``.

        Returns:
            Optional[str]: The cache source, or None when no global config is set
            or the key is empty.
        """
        docker_config = getattr(self.global_config, "docker", None)
        return getattr(docker_config, "cache_from", None) or None

    def _update_cache_platform(self) -> None:
        """Update image cache platform when target platform changes.

        Ensures cache isolation by switching to the platform-specific cache
        file. ``update_parameters`` calls it when the singleton is re-entered
        with a changed global config.
        """
        current_platform = self.get_target_platform()

        if self.image_cache.target_platform != current_platform:
            self.image_cache.set_target_platform(current_platform)
            self.logger.debug(f"Updated image cache platform to: {current_platform}")

    def _build_with_buildx(
        self,
        impl_name: str,
        dockerfile_path: Path,
        context_path: Path,
        build_args: Dict[str, Any],
        config: Dict[str, Any],
        version: str,
        tag_version: str = "latest",
        experiment_id: Optional[str] = None,
        image_tag: Optional[str] = None,
    ) -> Optional[str]:
        """Build a Docker image using Docker Buildx for cross-platform builds.

        Args:
            impl_name: The name of the implementation
            version: The version of the implementation
            dockerfile_path: The path to the Dockerfile
            context_path: The path to the build context
            build_args: Build arguments to pass to docker build
            config: Configuration dictionary containing build parameters
            tag_version: The tag version for the Docker image. Defaults to "latest"
            experiment_id: Optional experiment ID for tracking
            image_tag: Optional pre-computed image tag

        Returns:
            Optional[str]: The tag of the built Docker image, or None if build failed

        Raises:
            DockerBuildException: If Docker Buildx is older than 0.17.0, or the
                buildx build fails or times out
        """
        try:
            # Check if Docker client is available
            if self.client is None:
                self.logger.error(
                    "Docker client is not available. Cannot build Docker image with buildx."
                )
                raise DockerBuildException(
                    message="Docker client is not available. Please check Docker daemon is running.",
                    image_name=impl_name,
                    dockerfile=str(dockerfile_path),
                    build_error="Docker client not initialized",
                )

            # The build passes --debug, which an older Buildx rejects
            self._check_buildx_minimum_version(impl_name, dockerfile_path)

            # Get buildx configuration - use Docker's default builder instead of custom name
            # Resolve which buildx builder to use
            builder_name = "default"
            if (
                hasattr(self, "global_config")
                and self.global_config
                and hasattr(self.global_config, "docker")
                and hasattr(self.global_config.docker, "buildx_builder")
            ):
                builder_name = self.global_config.docker.buildx_builder

            # Ensure Docker context is properly configured for the specific builder
            if not self._ensure_buildx_context(builder_name):
                self.logger.error(
                    f"Failed to ensure proper Docker context for Buildx builder '{builder_name}'"
                )
                raise DockerBuildException(
                    message=f"Failed to configure Docker context for Buildx builder '{builder_name}'",
                    image_name=impl_name,
                    dockerfile=str(dockerfile_path),
                    build_error="Docker context configuration failed",
                )

            # For "default" builder, skip custom setup - use Docker's built-in default
            if builder_name != "default":
                # Setup buildx builder only for custom builders
                if not self._setup_buildx_builder(builder_name):
                    raise DockerBuildException(
                        message=f"Failed to setup buildx builder: {builder_name}",
                        image_name=impl_name,
                        dockerfile=str(dockerfile_path),
                        build_error="Buildx builder setup failed",
                    )

            # Extract build and runtime modes from config
            build_mode = config.get("build_mode", "")
            runtime_mode = config.get("runtime_mode", "minimal")
            z3_source = config.get("z3_source", "")
            _valid_z3_sources = {"local", "pip", ""}
            if z3_source and z3_source not in _valid_z3_sources:
                self.logger.warning(
                    "Unknown z3_source value '%s', falling back to 'local'. "
                    "Valid values: local, pip",
                    z3_source,
                )
                z3_source = "local"
            # A SOURCE_REPOSITORY in the user build_args names the repository
            # too; the service's source_repository wins when both are set.
            source_repository = effective_source_repository(
                config.get("source_repository"),
                (config.get("resolved_docker") or {}).get("build_args"),
            )
            # gdb's compile flags, set by the service manager only when the
            # service's build file takes them; they give the image its own tag.
            debug_cflags = config.get("debug_cflags") or ""
            target_platform = self.get_target_platform()

            # Construct image tag with mode information
            image_tag = self.generate_image_tag(
                impl_name=impl_name,
                version=version,
                tag_version=tag_version,
                build_mode=build_mode,
                runtime_mode=runtime_mode,
                target_platform=target_platform,
                z3_source=z3_source,
                source_repository=source_repository,
                debug_cflags=debug_cflags,
                build_args=self.build_args_in_name(
                    dockerfile_path, config.get("resolved_docker")
                ),
            )
            self.logger.info(
                "Building Docker image '%s' with buildx for platform '%s'",
                image_tag,
                target_platform,
            )
            # Prepare build arguments
            dependencies = config.get("dependencies", {})
            dependencies_json = json.dumps(dependencies) if dependencies else "[]"

            build_platform = self._get_host_platform()

            # Extract architecture from platform strings (e.g., "linux/arm64" -> "arm64")
            target_arch = (
                target_platform.split("/")[-1]
                if "/" in target_platform
                else target_platform
            )
            target_os = (
                target_platform.split("/")[0] if "/" in target_platform else "linux"
            )
            build_arch = (
                build_platform.split("/")[-1]
                if "/" in build_platform
                else build_platform
            )
            build_os = (
                build_platform.split("/")[0] if "/" in build_platform else "linux"
            )

            # Start with per-service user build_args (lowest priority)
            resolved_docker = config.get("resolved_docker", None)
            user_build_args = {}
            if resolved_docker is not None:
                user_build_args = resolved_docker.get("build_args", {})
                self.logger.debug(
                    "Using per-service resolved Docker configuration for buildx build arguments"
                )

            # Framework args take precedence over user-supplied build_args
            framework_build_args = {
                "VERSION": config.get("commit", "master"),
                "DEPENDENCIES": dependencies_json,
                "BUILD_MODE": build_mode,
                "RUNTIME_MODE": config.get("runtime_mode", "minimal"),
                "Z3_SOURCE": z3_source or "local",
                "BASE_IMAGE": self.generate_image_tag(
                    impl_name="panther_base_service",
                    version="",
                    tag_version="latest",
                    build_mode="",
                    runtime_mode=runtime_mode,
                    target_platform=target_platform,
                ),
                "TARGETPLATFORM": target_platform,
                "BUILDPLATFORM": build_platform,
                "TARGETARCH": target_arch,
                "TARGETOS": target_os,
                "BUILDARCH": build_arch,
                "BUILDOS": build_os,
            }
            # Only a service that names its repository passes it; otherwise the
            # Dockerfile's own ARG SOURCE_REPOSITORY default applies.
            if source_repository:
                framework_build_args["SOURCE_REPOSITORY"] = source_repository
            if debug_cflags:
                framework_build_args["DEBUG_CFLAGS"] = debug_cflags
            # Merge: framework build_args override user-supplied build_args on key collision
            build_args = {**user_build_args, **framework_build_args}
            if not source_repository:
                # A blank or non-str user SOURCE_REPOSITORY would replace the
                # Dockerfile's default URL; it counts as unset.
                build_args.pop("SOURCE_REPOSITORY", None)
            if not debug_cflags:
                # Only gdb's fields set the flags; build_image, which calls this
                # method, already warned of a user value it drops.
                build_args.pop("DEBUG_CFLAGS", None)

            # Calculate relative path from context to dockerfile
            # For buildx, prefer Dockerfile.buildkit if it exists
            # Note: Dockerfile.multistage is excluded as it relies on deadsnakes PPA
            # which is broken on Ubuntu 20.04 for Python 3.10
            buildkit_candidates = [
                Path(dockerfile_path).parent / "Dockerfile.buildkit",
                dockerfile_path,  # fallback to original
            ]

            selected_dockerfile = None
            for candidate in buildkit_candidates:
                if candidate.exists():
                    selected_dockerfile = candidate
                    self.logger.info(
                        "Selected Dockerfile for buildx: %s", selected_dockerfile
                    )
                    break

            if selected_dockerfile is None:
                # This should never happen since dockerfile_path is the fallback
                raise DockerBuildException(
                    message=f"No suitable Dockerfile found for buildx build",
                    image_name=impl_name,
                    dockerfile=str(dockerfile_path),
                    build_error="Dockerfile not found",
                )

            relative_dockerfile_path = selected_dockerfile.relative_to(context_path)

            # Construct buildx command
            buildx_cmd = [
                "docker",
                "buildx",
                "build",
                # "--builder",
                # builder_name,
                "--platform",
                target_platform,
                "--file",
                str(relative_dockerfile_path),
                "--tag",
                image_tag,
                "--label",
                f"{PANTHER_BUILT_LABEL}=true",
                "--debug",
                "--load",  # Load the image into local Docker daemon
            ]

            # For base service images, also create platform-agnostic tags for compatibility
            # This ensures dependent services can find their base images without platform suffixes
            if "base_service" in impl_name.lower():
                # Generate platform-agnostic tag (e.g., panther_base_service:latest)
                base_tag_parts = image_tag.split(":")
                if len(base_tag_parts) == 2:
                    base_name, tag_with_platform = base_tag_parts
                    # Remove platform suffix from tag
                    # Note: Platform suffix must match sanitized format where '/' becomes '-'
                    platform_suffix = self._get_cache_key_suffix()
                    if tag_with_platform.endswith(platform_suffix):
                        platform_agnostic_tag = (
                            f"{base_name}:{tag_with_platform[:-len(platform_suffix)]}"
                        )
                        buildx_cmd.extend(["--tag", platform_agnostic_tag])
                        self.logger.info(
                            "Adding platform-agnostic tag for base service: %s",
                            platform_agnostic_tag,
                        )

            buildx_cmd.append(str(context_path))

            # Add build arguments with proper shell escaping for JSON values
            for key, value in build_args.items():
                # For complex values like JSON, pass them as separate arguments to avoid shell parsing issues
                buildx_cmd.extend(["--build-arg", f"{key}={value}"])

            # Add network mode
            buildx_cmd.extend(["--network", "host"])

            # Resolve force_build and no_cache from per-service overrides or global config.
            # force_build = "should we rebuild even if image exists" (skip image-level cache)
            # no_cache = "should we also skip Docker layer cache" (passes --no-cache)
            if resolved_docker is not None:
                force_build = bool(
                    resolved_docker.get("force_build_docker_image", False)
                    or resolved_docker.get("no_docker_cache", False)
                )
                no_cache = bool(resolved_docker.get("no_docker_cache", False))
            elif (
                hasattr(self, "global_config")
                and self.global_config
                and hasattr(self.global_config, "docker")
            ):
                force_build = bool(
                    getattr(
                        self.global_config.docker, "force_build_docker_image", False
                    )
                    or getattr(self.global_config.docker, "no_docker_cache", False)
                )
                no_cache = bool(
                    getattr(self.global_config.docker, "no_docker_cache", False)
                )
            else:
                force_build = True
                no_cache = False

            # Pass --no-cache only when no_docker_cache is set and only on the
            # first build of each tag to prevent stale layer cache while avoiding
            # redundant full rebuilds in the same session.
            if no_cache and not DockerBuilder.was_built_this_session(image_tag):
                buildx_cmd.append("--no-cache")
                self.logger.info(
                    "no_docker_cache: passing --no-cache for first build of %s",
                    image_tag,
                )

            cache_from = self._get_cache_from()
            if cache_from:
                buildx_cmd.extend(["--cache-from", cache_from])

            self.logger.debug(
                "Executing buildx command: %s", " ".join(_masked_build_args(buildx_cmd))
            )

            delete_earlier_build_record(self.logger)

            # Track build start time
            build_start_time = time.time()

            task_name = f"Building Docker image '{image_tag}' with buildx"

            # Ensure context is set right before executing the BuildX command
            # This handles cases where context switching might not persist across process boundaries
            original_context = None
            build_timeout = None
            # The build log holds the output only once it is closed without
            # error
            log_written = False
            # Only the last lines, for a timed-out build whose output no build
            # log holds: a failed build's exception keeps this frame through
            # its traceback, for as long as a caller keeps the exception
            tail = collections.deque(maxlen=BUILDX_TIMEOUT_TAIL_LINES)
            try:
                # Get current context to restore later
                context_result = subprocess.run(
                    ["docker", "context", "show"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if context_result.returncode == 0:
                    original_context = context_result.stdout.strip()

                # Switch to default context for BuildX command if not already there
                if original_context != "default":
                    self.logger.debug(
                        "Switching to default context for BuildX command execution"
                    )
                    switch_result = subprocess.run(
                        ["docker", "context", "use", "default"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    if switch_result.returncode != 0:
                        self.logger.warning(
                            f"Failed to switch to default context: {switch_result.stderr}"
                        )

                log_f = None
                log_writable = False
                build = None
                lines = None

                def relay():
                    """Write each line to the build log; yield it to the parser."""
                    nonlocal log_writable
                    for line in lines:
                        tail.append(line)
                        if log_writable:
                            text = line.strip("\r\n")
                            try:
                                log_f.write(f"{task_name}:{text}\n")
                                # Flushed per line: the log shows a hung step
                                log_f.flush()
                            except (OSError, ValueError) as e:
                                # A build log that cannot be written (a full
                                # disk, a closed file) leaves the build's own
                                # outcome and its console output as they were
                                log_writable = False
                                self.logger.warning(
                                    "Could not write the Buildx build log of "
                                    "'%s': %s",
                                    image_tag,
                                    e,
                                )
                        yield {"stream": line}

                # Execute buildx build, relaying each output line while it runs
                try:
                    # The output is decoded with the locale's preferred
                    # encoding; a RUN step's bytes it cannot decode are
                    # replaced, so they cannot turn the build's outcome into a
                    # decode error. The command starts before the build log is
                    # opened, so a command that cannot start leaves the
                    # previous build log as it was
                    build = _StreamedBuildCommand(
                        buildx_cmd, str(context_path), BUILDX_BUILD_TIMEOUT_SECONDS
                    )
                    # The build log is opened inside the try that closes it,
                    # so a build that never starts leaves no log open
                    if self.build_log_file:
                        try:
                            buildx_tag = (
                                image_tag.replace(":", "_").replace("/", "_")
                                + "_buildx"
                            )
                            log_filename = self._get_build_log_path(buildx_tag)
                            self.logger.debug(
                                "Opening buildx log file at: %s", log_filename
                            )
                            if not os.path.isabs(log_filename):
                                self.logger.debug(
                                    "Current working directory: %s", os.getcwd()
                                )
                            # A character the log's encoding cannot hold is
                            # replaced, so the lines after it are kept
                            log_f = open(log_filename, "w", errors="replace")
                        except OSError as e:
                            # A build log that cannot be opened (a missing or
                            # read-only directory) leaves the build's own outcome
                            # as it was. The output still reaches the console; a
                            # timed-out build logs its last lines at ERROR below
                            self.logger.warning(
                                "Could not open the Buildx build log of '%s': %s",
                                image_tag,
                                e,
                            )
                    log_writable = log_f is not None
                    lines = build.lines()
                    # One call for the whole build: the parser keeps a failed
                    # step's output until its failure line
                    self.docker_logger.log_docker_output(relay(), task_name, None)
                    # The build runs to its end even if the relay stopped early
                    for line in lines:
                        tail.append(line)
                    result = build.result()
                except subprocess.TimeoutExpired as e:
                    # The lines read before the build was stopped were relayed
                    # and written to the build log as they arrived
                    build_timeout = e
                    result = subprocess.CompletedProcess(
                        e.cmd, None, _captured_text(e.output), _captured_text(e.stderr)
                    )
                    # The build error raised below has the timeout as its
                    # context: the timeout keeps none of the output, which a
                    # caller that keeps that error would keep with it
                    e.output = None
                    e.stderr = None
                finally:
                    if lines is not None:
                        lines.close()
                    if build is not None:
                        # An error before the first line was read (the
                        # parser's start, Ctrl-C) leaves the command running:
                        # closing an unstarted lines() does not stop it
                        build.close()
                        # A failed or early-stopped build's exception keeps
                        # this frame: the build keeps none of the output read
                        # so far (a process the kill does not reach can add
                        # more)
                        build.discard_output()
                    if log_f is not None:
                        try:
                            log_f.close()
                        except (OSError, ValueError) as e:
                            # A build log whose last flush fails (a full disk)
                            # leaves the build's own outcome and its console
                            # output as they were
                            if log_writable:
                                self.logger.warning(
                                    "Could not write the Buildx build log of "
                                    "'%s': %s",
                                    image_tag,
                                    e,
                                )
                            log_writable = False
                log_written = log_writable

            finally:
                # Restore original context if we switched it
                if original_context and original_context != "default":
                    self.logger.debug(f"Restoring original context: {original_context}")
                    restore_cmd = ["docker", "context", "use", original_context]
                    try:
                        # Output the locale's preferred encoding cannot decode
                        # is replaced: only a timeout or an OSError is left,
                        # and both are caught below
                        restore_result = subprocess.run(
                            restore_cmd,
                            capture_output=True,
                            text=True,
                            errors="replace",
                            timeout=5,
                        )
                    except subprocess.TimeoutExpired as e:
                        # The build's own outcome stands
                        self.logger.warning(
                            "Failed to restore original context: '%s' timed out "
                            "after %g seconds",
                            " ".join(e.cmd),
                            e.timeout,
                        )
                    except OSError as e:
                        # A docker CLI removed or replaced during the build:
                        # the build's own outcome stands
                        self.logger.warning(
                            "Failed to restore original context: '%s' failed: %s",
                            " ".join(restore_cmd),
                            e,
                        )
                    else:
                        if restore_result.returncode != 0:
                            self.logger.warning(
                                "Failed to restore original context: %s",
                                restore_result.stderr,
                            )

            if build_timeout is not None and not log_written and tail:
                # A timed-out build's lines reached the console as they
                # arrived, with no complete line. With no build log holding
                # them, its last lines name the step that hung
                tail_lines = [line.strip("\r\n") for line in tail]
                self.logger.error(
                    "Buildx build of '%s' timed out with no build log; "
                    "its last output lines (%d):\n%s",
                    image_tag,
                    len(tail_lines),
                    "\n".join(tail_lines),
                )

            if build_timeout is not None:
                raise build_timeout

            # Check if build succeeded
            if result.returncode != 0:
                error_msg = result.stderr or "Unknown buildx build error"
                self.logger.error(
                    "Buildx build failed for '%s': %s", image_tag, error_msg
                )
                raise DockerBuildException(
                    message=f"Buildx build failed: {error_msg}",
                    image_name=impl_name,
                    dockerfile=str(dockerfile_path),
                    build_error=error_msg,
                )

            build_time = time.time() - build_start_time

            # Get image ID from local Docker daemon (buildx doesn't return image ID directly)
            try:
                image = self.client.images.get(image_tag)
            except Exception as e:
                self.logger.warning(
                    "Could not get image ID for cache registration: %s", e
                )
                raise DockerBuildException(
                    message=f"Failed to retrieve image ID for '{image_tag}'",
                    image_name=impl_name,
                    dockerfile=str(dockerfile_path),
                    build_error="Image ID retrieval failed",
                )

            self._register_built_image(
                image_id=image.id,
                image_tag=image_tag,
                build_time_seconds=build_time,
                experiment_id=experiment_id,
            )
            DockerBuilder.mark_session_built(image_tag)

            self.logger.info(
                "Successfully built Docker image '%s' with buildx for platform '%s'",
                image_tag,
                self.get_target_platform(),
            )

            return image_tag

        except subprocess.TimeoutExpired as e:
            if list(e.cmd[:3]) == ["docker", "buildx", "build"]:
                hours = BUILDX_BUILD_TIMEOUT_SECONDS // 3600
                error_msg = f"Buildx build timeout after {hours} hours for {image_tag}"
                build_error = "Build timeout"
            else:
                # The 5-second 'docker context' calls before the build (a
                # timed-out restore after it is only logged)
                error_msg = (
                    f"Docker context command '{' '.join(e.cmd)}' timed out after "
                    f"{e.timeout:g} seconds around the Buildx build of {image_tag}"
                )
                build_error = "Docker context timeout"
            self.logger.error(error_msg)
            raise DockerBuildException(
                message=error_msg,
                image_name=impl_name,
                dockerfile=str(dockerfile_path),
                build_error=build_error,
            )
        except Exception as e:
            self.logger.error("Buildx build failed for '%s': %s", impl_name, e)
            self.handle_error(
                error=e,
                operation=f"buildx build Docker image '{impl_name}'",
                severity=ErrorSeverity.CRITICAL,
                category=ErrorCategory.DOCKER_BUILD,
                additional_context={
                    "impl_name": impl_name,
                    "dockerfile_path": str(dockerfile_path),
                    "context_path": str(context_path),
                    "target_platform": self.get_target_platform(),
                },
            )
            raise

    def build_image(
        self,
        impl_name: str,
        version: str,
        dockerfile_path: Path,
        context_path: Path,
        config: Dict[str, Any],
        tag_version: str = "latest",
        remove_dangling: bool = False,
        experiment_id: Optional[str] = None,
        image_tag: Optional[str] = None,
    ) -> Optional[str]:
        """Build Docker image with cross-platform support.

        Builds Docker image using regular Docker API or BuildX for cross-platform builds.
        Automatically selects build method based on Dockerfile requirements, target platform,
        and configuration. Supports build mode validation and comprehensive error
        handling with graceful fallbacks. Always starts a build: a caller that would
        rather use an image already there under its name asks ``image_exists`` first.

        Args:
            impl_name: Implementation name for image tagging (e.g., 'my_service')
            version: Version string for image tagging (e.g., 'v1.0', 'latest')
            dockerfile_path: Absolute path to Dockerfile
            context_path: Absolute path to build context directory
            config: Build configuration containing:
                - build_mode: Build optimization ('', 'debug-asan', 'rel-lto')
                - runtime_mode: Runtime configuration ('minimal', 'debug', 'profile')
                - dependencies: Dict of service dependencies
                - commit: Git commit or version identifier
                - source_repository: Optional repository URL; when set, it is
                  passed as the SOURCE_REPOSITORY build argument and its short
                  hash ends the image tag. A SOURCE_REPOSITORY in
                  resolved_docker's build_args counts the same way when this
                  is unset; when both are set, this one wins. A blank or
                  non-str value counts as unset (see
                  ``tag_generator.effective_source_repository``).
                - debug_cflags: Optional compile flags (gdb's ``-g`` and
                  ``-O<level>``); when set, they are passed as the
                  DEBUG_CFLAGS build argument and give the image its own tag
                  (never the base image's). Unset, a DEBUG_CFLAGS in
                  resolved_docker's build_args is dropped with a WARNING.
                - resolved_docker: The service's resolved Docker settings. Those
                  of its build_args that ``build_args_in_name`` returns give the
                  image its own tag.
                - BASE_IMAGE: Base image name for Dockerfile
            tag_version: Docker tag version suffix (default: 'latest')
            remove_dangling: Remove the dangling images PANTHER built after
                a docker-py build (default: False). A Buildx build returns
                before that step and removes nothing.
            experiment_id: Optional experiment identifier for tracking
            image_tag: The name a standard build gives the image, for a caller
                that looked it up under that name first. When None, it is
                generated from the arguments above and the build's platform. A
                Buildx build always generates it, for this Dockerfile's platform.

        Returns:
            Docker image tag on success, None if build failed or skipped

        Raises:
            DockerBuildException: Build operation failed with detailed context
            PantherException: Validation error or Docker daemon unavailable

        Examples:
            Basic build::

                tag = builder.build_image(
                    impl_name="web_service",
                    version="v2.1.0",
                    dockerfile_path=Path("docker/Dockerfile"),
                    context_path=Path("."),
                    config={"build_mode": "release"}
                )

            Cross-platform build::

                config = {
                    "build_mode": "rel-lto",
                    "runtime_mode": "debug",
                    "dependencies": {"auth": "v1.0"}
                }
                tag = builder.build_image("api", "latest", dockerfile, context, config)

        Requires:
            - Docker daemon accessible and responsive
            - Dockerfile exists and readable
            - Build context directory accessible
            - Sufficient disk space for image layers

        Ensures:
            - Build logs written to experiment-specific directories
            - Platform-appropriate build method selected automatically
            - Graceful error handling with detailed diagnostics

        Complexity: O(n) where n is build context size + Dockerfile complexity
        Concurrency: Blocks on Docker daemon I/O, thread-safe for singleton access
        """
        try:
            # Fast-fail validation before expensive build operation
            self._validate_build_prerequisites(
                impl_name, dockerfile_path, context_path, config
            )

            if self.client is None:
                self.logger.error(
                    "Docker client is not available. Cannot build Docker image."
                )
                raise DockerBuildException(
                    message="Docker client is not available. Please check Docker daemon is running.",
                    image_name=impl_name,
                    dockerfile=str(dockerfile_path),
                    build_error="Docker client not initialized",
                )

            # Extract build and runtime modes from config
            build_mode = self.validate_build_mode_for_architecture(
                config.get("build_mode", "")
            )
            runtime_mode = config.get("runtime_mode", "minimal")
            z3_source = config.get("z3_source", "")
            _valid_z3_sources = {"local", "pip", ""}
            if z3_source and z3_source not in _valid_z3_sources:
                self.logger.warning(
                    "Unknown z3_source value '%s', falling back to 'local'. "
                    "Valid values: local, pip",
                    z3_source,
                )
                z3_source = "local"
            # A SOURCE_REPOSITORY in the user build_args names the repository
            # too; the service's source_repository wins when both are set.
            source_repository = effective_source_repository(
                config.get("source_repository"),
                (config.get("resolved_docker") or {}).get("build_args"),
            )
            # gdb's compile flags, set by the service manager only when the
            # service's build file takes them; they give the image its own tag.
            debug_cflags = config.get("debug_cflags") or ""
            resolved_docker = config.get("resolved_docker", None)

            # Only prefer Dockerfile.buildkit if use_buildx is enabled in config
            # Note: Dockerfile.multistage is excluded as it relies on deadsnakes PPA
            # which is broken on Ubuntu 20.04 for Python 3.10
            if resolved_docker is not None:
                use_buildx_config = resolved_docker.get("use_buildx", True)
            else:
                use_buildx_config = (
                    hasattr(self, "global_config")
                    and self.global_config
                    and hasattr(self.global_config, "docker")
                    and self.global_config.docker.use_buildx
                )

            if use_buildx_config:
                buildkit_candidates = [
                    Path(dockerfile_path).parent / "Dockerfile.buildkit",
                    dockerfile_path,  # fallback to original
                ]
            else:
                # When use_buildx is false, only use regular Dockerfile
                buildkit_candidates = [dockerfile_path]

            selected_dockerfile = None
            for candidate in buildkit_candidates:
                if candidate.exists():
                    selected_dockerfile = candidate
                    self.logger.debug(
                        "Selected Dockerfile (use_buildx=%s): %s",
                        use_buildx_config,
                        selected_dockerfile,
                    )
                    break

            if selected_dockerfile is None:
                # This should never happen since dockerfile_path is the fallback
                raise DockerBuildException(
                    message="No suitable Dockerfile found for regular build",
                    image_name=impl_name,
                    dockerfile=str(dockerfile_path),
                    build_error="Dockerfile not found",
                )

            # The platform of this build, by the file it uses: its image's name, its
            # arguments and Docker are all given this one
            target_platform = self.get_effective_build_platform(selected_dockerfile)

            # Construct image tag with mode information
            image_tag = image_tag or self.generate_image_tag(
                impl_name=impl_name,
                version=version,
                tag_version=tag_version,
                build_mode=build_mode,
                runtime_mode=runtime_mode,
                target_platform=target_platform,
                z3_source=z3_source,
                source_repository=source_repository,
                debug_cflags=debug_cflags,
                build_args=self.build_args_in_name(dockerfile_path, resolved_docker),
            )

            dependencies = config.get("dependencies", {})
            build_platform = self._get_host_platform()

            # Extract architecture from platform strings (e.g., "linux/arm64" -> "arm64")
            target_arch = (
                target_platform.split("/")[-1]
                if "/" in target_platform
                else target_platform
            )
            target_os = (
                target_platform.split("/")[0] if "/" in target_platform else "linux"
            )
            build_arch = (
                build_platform.split("/")[-1]
                if "/" in build_platform
                else build_platform
            )
            build_os = (
                build_platform.split("/")[0] if "/" in build_platform else "linux"
            )

            # Start with per-service user build_args (lowest priority)
            user_build_args = {}
            if resolved_docker is not None:
                user_build_args = resolved_docker.get("build_args", {})
                self.logger.debug(
                    "Using per-service resolved Docker configuration for build arguments"
                )

            # Framework args take precedence over user-supplied build_args
            framework_build_args = {
                "VERSION": config.get("commit", "production"),
                "DEPENDENCIES": json.dumps(dependencies) if dependencies else "[]",
                "BUILD_MODE": build_mode,
                "RUNTIME_MODE": config.get("runtime_mode", "minimal"),
                "Z3_SOURCE": z3_source or "local",
                "TARGETPLATFORM": target_platform,
                "BASE_IMAGE": self.generate_image_tag(
                    impl_name="panther_base_service",
                    version="",
                    tag_version="latest",
                    build_mode="",
                    runtime_mode=runtime_mode,
                    target_platform=target_platform,
                ),
                "BUILDPLATFORM": build_platform,
                "TARGETARCH": target_arch,
                "TARGETOS": target_os,
                "BUILDARCH": build_arch,
                "BUILDOS": build_os,
            }
            # Only a service that names its repository passes it; otherwise the
            # Dockerfile's own ARG SOURCE_REPOSITORY default applies.
            if source_repository:
                framework_build_args["SOURCE_REPOSITORY"] = source_repository
            if debug_cflags:
                framework_build_args["DEBUG_CFLAGS"] = debug_cflags
            # Merge: user args first, then framework args override
            build_args = {**user_build_args, **framework_build_args}
            if not source_repository:
                # A blank or non-str user SOURCE_REPOSITORY would replace the
                # Dockerfile's default URL; it counts as unset.
                build_args.pop("SOURCE_REPOSITORY", None)
            if not debug_cflags and "DEBUG_CFLAGS" in build_args:
                # A user value would change the binary under the plain tag.
                build_args.pop("DEBUG_CFLAGS")
                self.logger.warning(
                    "DEBUG_CFLAGS in docker.build_args is not passed to the build "
                    "of '%s': only gdb's debug_symbols and optimization_level set "
                    "the compile flags",
                    image_tag,
                )

            self.logger.debug(
                "Receiving configuration (%s) for building Docker image with tag='%s' with version='%s' from Dockerfile='%s' in context='%s' with arguments=%s for target architecture='%s' on host platform='%s'",
                mask_sensitive(config),
                image_tag,
                version,
                dockerfile_path,
                context_path,
                mask_sensitive(build_args),
                self.get_target_platform(),
                self._get_host_platform(),
            )

            # Resolve no_cache from per-service overrides or global config.
            # no_cache = "should we skip Docker layer cache" (passes nocache=True)
            if resolved_docker is not None:
                no_cache = bool(resolved_docker.get("no_docker_cache", False))
            elif (
                hasattr(self, "global_config")
                and self.global_config
                and hasattr(self.global_config, "docker")
            ):
                no_cache = bool(
                    getattr(self.global_config.docker, "no_docker_cache", False)
                )
            else:
                no_cache = False

            log_f = None

            # Calculate relative path from context to dockerfile for Docker API
            relative_dockerfile_path = selected_dockerfile.relative_to(context_path)

            # Track build start time
            _build_start_time = time.time()

            # Check if we should use buildx for this build
            if self._should_use_buildx(selected_dockerfile):
                # Use buildx for cross-platform builds
                return self._build_with_buildx(
                    impl_name=impl_name,
                    dockerfile_path=dockerfile_path,
                    context_path=context_path,
                    build_args=build_args,
                    config=config,
                    version=version,
                    tag_version=tag_version,
                    experiment_id=experiment_id,
                    image_tag=image_tag,
                )

            # Use regular Docker build for same-platform builds
            self.logger.info(
                "Building Docker image '%s' using standard Docker build for platform '%s'",
                image_tag,
                target_platform,
            )

            # Read before the build log opens, so that nothing between the open
            # and the try that closes it can raise
            cache_from = self._get_cache_from()

            delete_earlier_build_record(self.logger)

            # Open the build log file if specified
            if self.build_log_file:
                try:
                    # Making the log's folder can fail too (a path through a file)
                    log_filename = self._get_build_log_path(image_tag)
                    # A character the log's encoding cannot hold is replaced,
                    # so the lines after it are kept
                    log_f = open(log_filename, "w", errors="replace")
                except OSError as e:
                    # A build log that cannot be opened (a missing or read-only
                    # directory) leaves the build's own outcome as it was; the
                    # output still reaches the console
                    self.logger.warning(
                        "Could not open the build log of '%s': %s", image_tag, e
                    )

            try:
                try:
                    image, build_logs = self.client.images.build(
                        path=str(context_path),
                        dockerfile=str(relative_dockerfile_path),
                        tag=image_tag,
                        labels={PANTHER_BUILT_LABEL: "true"},
                        network_mode="host",
                        buildargs=build_args,
                        # The host's platform when buildx is disabled
                        platform=target_platform,
                        nocache=no_cache
                        and not DockerBuilder.was_built_this_session(image_tag),
                        cache_from=[cache_from] if cache_from else None,
                    )
                except BuildError as e:
                    self.logger.error(
                        "Failed to build Docker image '%s' : %s", image_tag, e
                    )
                    # The failed build's output is relayed while its build log
                    # is still open; DockerBuildException is a PantherException
                    self.docker_logger.log_and_raise_build_exception(
                        impl_name, dockerfile_path, image_tag, e, log_f
                    )

                self.docker_logger.log_docker_output(
                    build_logs, f"Building Docker image '{image_tag}'", log_f
                )
            finally:
                if log_f:
                    try:
                        log_f.close()
                    except OSError as e:
                        # A build log whose last flush fails (a full disk)
                        # leaves the build's own outcome as it was
                        self.logger.warning(
                            "Could not write the build log of '%s': %s", image_tag, e
                        )

            build_time = (
                time.time() - _build_start_time
                if "_build_start_time" in locals()
                else 0
            )

            self._register_built_image(
                image_id=image.id,
                image_tag=image_tag,
                build_time_seconds=build_time,
                experiment_id=experiment_id,
            )
            DockerBuilder.mark_session_built(image_tag)

            self.logger.info(
                "Successfully built Docker image '%s' with context '%s' and build args '%s'",
                image_tag,
                context_path,
                mask_sensitive(build_args),
            )

            # Clean up the dangling images PANTHER built, this build's included
            if remove_dangling:
                self.logger.info("Removing dangling images after build.")
                self.remove_dangling_images()

            return image_tag
        except PantherException:
            # Re-raise PantherExceptions (from fast-fail validation) without modification
            raise
        except Exception as e:
            # Handle unexpected errors with fast-fail handler
            tag_for_error = image_tag or f"{impl_name}_unknown"
            self.handle_error(
                error=e,
                operation=f"build Docker image '{impl_name}'",
                severity=ErrorSeverity.CRITICAL,
                category=ErrorCategory.DOCKER_BUILD,
                additional_context={
                    "impl_name": impl_name,
                    "dockerfile_path": str(dockerfile_path),
                    "context_path": str(context_path),
                },
            )
            # The build log, if any, is closed by now; an unexpected error
            # carries no build output
            self.docker_logger.log_and_raise_build_exception(
                impl_name, dockerfile_path, tag_for_error, e, None
            )

    def build_args_in_name(
        self, dockerfile_path: Path, resolved_docker: Optional[Dict[str, Any]]
    ) -> Dict[str, str]:
        """Return the user's build arguments that an image is named after.

        A build and the look-up of its image both ask this, so that they give
        the same name. An argument counts when the build file that the build uses
        declares it with ``ARG`` and PANTHER does not decide it
        (``FRAMEWORK_BUILD_ARGS``).

        Args:
            dockerfile_path: The ``Dockerfile`` handed to the build, which uses
                the ``Dockerfile.buildkit`` beside it when Buildx is to be used.
            resolved_docker: The service's resolved Docker settings, whose
                build_args hold the global ones and the service's own; None for
                an image that takes none, such as a base image.

        Returns:
            The arguments, by name; empty when none counts or when the build file
            cannot be read, which the build itself reports.
        """
        given = {
            name: value
            for name, value in ((resolved_docker or {}).get("build_args") or {}).items()
            if name not in FRAMEWORK_BUILD_ARGS
        }
        if not given:
            return {}
        build_file = dockerfile_path.with_name("Dockerfile.buildkit")
        if not build_file.exists() or not (
            resolved_docker.get("use_buildx", True)
            or self._should_use_buildx(dockerfile_path)
        ):
            build_file = dockerfile_path
        try:
            text = build_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}
        declared = declared_build_args(text)
        return {name: value for name, value in given.items() if name in declared}

    def generate_image_tag(
        self,
        impl_name: str,
        version: str,
        tag_version: str,
        build_mode: str = "",
        runtime_mode: str = "minimal",
        target_platform: str = "",
        z3_source: str = "",
        source_repository: Optional[str] = None,
        debug_cflags: str = "",
        build_args: Optional[Mapping[str, str]] = None,
    ) -> str:
        """Generate Docker image tag. Delegates to ``tag_generator`` module.

        Args:
            impl_name: Implementation name (e.g., 'picoquic').
            version: Version string (e.g., 'rfc9000'); empty for none.
            tag_version: Tag version (e.g., 'latest').
            build_mode: Build mode; empty for the default.
            runtime_mode: Runtime mode; 'minimal' adds no suffix.
            target_platform: Target platform (e.g., 'linux/amd64').
            z3_source: Z3 build source; 'local' and empty add no suffix.
            source_repository: The service's ``source_repository`` URL. When
                set, a short hash of it ends the tag, so a fork gets its own
                image; when unset, blank or not a ``str``, the tag is
                unchanged.
            debug_cflags: The compile flags the image is built with (gdb's
                ``-g`` and ``-O<level>``); when set, they follow the runtime
                mode in the tag. Empty adds nothing.
            build_args: The user's build arguments the image is named after
                (``build_args_in_name``); a short hash of them follows the
                platform. None or empty adds nothing.

        Returns:
            The sanitized image tag.
        """
        return _generate_image_tag(
            impl_name=impl_name,
            version=version,
            tag_version=tag_version,
            build_mode=build_mode,
            runtime_mode=runtime_mode,
            target_platform=target_platform,
            z3_source=z3_source,
            source_repository=source_repository,
            debug_cflags=debug_cflags,
            build_args=build_args,
        )

    def _validate_build_prerequisites(
        self,
        impl_name: str,
        dockerfile_path: Path,
        context_path: Path,
        config: Dict[str, Any],
    ) -> None:
        """Validate all prerequisites before starting Docker build operation.

        Args:
            impl_name: The name of the implementation
            dockerfile_path: Path to the Dockerfile
            context_path: Path to the build context
            config: Configuration dictionary containing build parameters

        Raises:
            PantherException: If any validation fails
        """
        # Validate implementation name
        if not impl_name or not isinstance(impl_name, str):
            raise PantherException(
                message=f"Invalid implementation name: {impl_name}",
                severity=ErrorSeverity.CRITICAL,
                category=ErrorCategory.DOCKER_BUILD,
                context={"impl_name": impl_name},
            )

        # Validate Dockerfile exists and is readable
        if not dockerfile_path.exists():
            raise PantherException(
                message=f"Dockerfile not found: {dockerfile_path}",
                severity=ErrorSeverity.CRITICAL,
                category=ErrorCategory.DOCKER_BUILD,
                context={"dockerfile_path": str(dockerfile_path)},
            )

        if not dockerfile_path.is_file():
            raise PantherException(
                message=f"Dockerfile path is not a file: {dockerfile_path}",
                severity=ErrorSeverity.CRITICAL,
                category=ErrorCategory.DOCKER_BUILD,
                context={"dockerfile_path": str(dockerfile_path)},
            )

        # Validate build context exists and is accessible
        if not context_path.exists():
            raise PantherException(
                message=f"Build context path not found: {context_path}",
                severity=ErrorSeverity.CRITICAL,
                category=ErrorCategory.DOCKER_BUILD,
                context={"context_path": str(context_path)},
            )

        if not context_path.is_dir():
            raise PantherException(
                message=f"Build context must be a directory: {context_path}",
                severity=ErrorSeverity.CRITICAL,
                category=ErrorCategory.DOCKER_BUILD,
                context={"context_path": str(context_path)},
            )

        # Validate Docker daemon is available
        if not self.is_docker_available():
            raise PantherException(
                message="Docker daemon is not available",
                severity=ErrorSeverity.CRITICAL,
                category=ErrorCategory.DOCKER_RUNTIME,
                context={"impl_name": impl_name},
            )

        # Validate configuration
        if not isinstance(config, dict):
            raise PantherException(
                message=f"Configuration must be a dictionary, got {type(config).__name__}",
                severity=ErrorSeverity.HIGH,
                category=ErrorCategory.CONFIGURATION,
                context={"config_type": type(config).__name__},
            )

        self.logger.debug(
            "Build prerequisites validated for '%s': Dockerfile=%s, Context=%s",
            impl_name,
            dockerfile_path,
            context_path,
        )

    def image_exists(self, image_tag: str) -> bool:
        """Check if a Docker image with the given tag exists locally.

        Delegates to DockerImageCache for resilient image checking.

        Args:
            image_tag: Tag of the Docker image.

        Returns:
            True if exists, else False.
        """
        return self.image_cache.image_exists(image_tag, self.client)

    def remove_dangling_images(self) -> bool:
        """Remove the dangling images PANTHER built (``<none>:<none>``).

        Delegates to DockerImageCache, which lists from the daemon only the
        dangling images labelled ``panther.built=true``.

        Returns:
            bool: True if every such image was removed, False if the listing
            failed, any image could not be removed, or the daemon stopped
            answering.
        """
        return self.image_cache.remove_dangling_images(self.client)

    def set_experiment_context(
        self, experiment_context: Optional[Union["ExperimentManager", "ITestCase"]]
    ):
        """Set the experiment context for DockerBuilder.

        This allows DockerBuilder to organize build logs and other outputs
        within the context of a specific experiment.

        Args:
            experiment_context: The experiment context object containing experiment metadata
        """
        self.experiment_context = experiment_context
        self.logger.debug("Experiment context set for DockerBuilder.")

    @classmethod
    def reset_singleton(cls):
        """Reset the singleton instance.

        This method should only be used in testing scenarios where
        a fresh instance is needed. It does not wait for a build in progress,
        but a construction after a reset made during a build waits for that
        build to end before it makes its own instance.
        """
        cls._instance = None
        with cls._session_built_tags_lock:
            cls._session_built_tags = set()

    @classmethod
    def mark_session_built(cls, image_tag: str) -> None:
        """Record that an image was freshly built in this session (thread-safe)."""
        with cls._session_built_tags_lock:
            cls._session_built_tags.add(image_tag)

    @classmethod
    def was_built_this_session(cls, image_tag: str) -> bool:
        """Check if an image was already freshly built in this session (thread-safe)."""
        with cls._session_built_tags_lock:
            return image_tag in cls._session_built_tags

    @classmethod
    def forget_session_built(cls) -> None:
        """Start a new session: no image counts as built in it yet (thread-safe).

        An experiment calls this once, when it starts to run its tests. A process
        can run several, and a file of an image can change in between.
        """
        with cls._session_built_tags_lock:
            cls._session_built_tags = set()

    @classmethod
    def get_instance(
        cls,
        build_log_file: bool = True,
        global_config: Optional["GlobalConfig"] = None,
        experiment_context: Optional[Union["ExperimentManager", "ITestCase"]] = None,
    ) -> "DockerBuilder":
        """Get the singleton instance of DockerBuilder.

        This method returns the singleton instance and allows updating
        configuration parameters even if the instance already exists.

        Args:
            build_log_file: Whether to create log files for Docker builds; read
                only when the instance is built
            global_config: Global configuration object containing Docker settings;
                on an existing instance, its docker.log_docker_image_build decides
                whether builds write log files
            experiment_context: Optional experiment context for organizing build logs

        Returns:
            The singleton DockerBuilder instance (with updated parameters if provided)
        """
        return cls(
            build_log_file=build_log_file,
            global_config=global_config,
            experiment_context=experiment_context,
        )

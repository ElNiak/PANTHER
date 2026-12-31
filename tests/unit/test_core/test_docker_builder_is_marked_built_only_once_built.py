"""A Docker builder asked for while it is being built waits for the build.

DockerBuilder is a singleton: every caller gets the same instance, and only the
first caller builds it. These cases check what the caller after a failed first
build gets, and that it closes the Docker client that build left; what a second
caller that arrives during the first build gets, also when the docker command
line hangs; what a reset made during a build, or just before ``__new__``
returns, leaves the callers; and that two first callers make one instance. The
last cases check that a later call changes the built builder's build log files,
and that the image cache gets the builder's Docker client also when the config
forces every build.

The Docker SDK, the image cache and ``subprocess.run`` are replaced, so no case
reaches a Docker daemon or runs a docker command. DOCKER_HOST names a socket
nothing listens on, and the builder leaves it as the fixture set it; the one
case that unsets it gets the builder's fallback, and the fixture puts the
variable back.
"""

import contextlib
import dis
import inspect
import logging
import os
import subprocess
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

import panther.core.docker_builder.docker_builder as docker_builder_module
import panther.core.docker_builder.utils.context_helper as context_helper
from panther.config.core.models.global_config import DockerConfig, GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder

#: How long a case waits for a thread it expects to finish.
THREAD_TIMEOUT = 10
#: How long the first build is held for a second caller that returns early.
SECOND_CALLER_GRACE = 2
#: A Docker host nothing listens on, so a builder keeps it as it is.
DEAD_DOCKER_HOST = "unix:///nonexistent.sock"


def failing_command(cmd, *args, **kwargs):
    """Stand in for ``subprocess.run`` with a command that exits 1."""
    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not run")


@pytest.fixture(autouse=True)
def fresh_docker_builder(monkeypatch):
    """Give each case an unbuilt singleton, a dead host and no docker command."""
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
    monkeypatch.setattr(subprocess, "run", failing_command)
    DockerBuilder.reset_singleton()
    yield
    DockerBuilder.reset_singleton()


@pytest.fixture
def docker_sdk(mock_docker_client):
    """Replace the builder module's Docker SDK with one whose client answers."""
    sdk = MagicMock(name="docker")
    sdk.from_env.return_value = mock_docker_client
    with patch.object(docker_builder_module, "docker", sdk):
        yield sdk


def held_image_cache(entered, release, image_cache):
    """Return a DockerImageCache stand-in whose construction waits for ``release``.

    Args:
        entered: Set when the build reaches the image cache.
        release: The build gets its image cache once this is set.
        image_cache: What the construction returns.

    Returns:
        A mock standing in for the DockerImageCache class.
    """

    def build(*args, **kwargs):
        entered.set()
        release.wait(timeout=THREAD_TIMEOUT)
        return image_cache

    return MagicMock(name="DockerImageCache", side_effect=build)


@pytest.fixture
def build(docker_sdk):
    """Return a function that asks for the builder, its image cache replaced."""

    def ask(**kwargs):
        with patch.object(docker_builder_module, "DockerImageCache", MagicMock()):
            return DockerBuilder.get_instance(**kwargs)

    return ask


def docker_settings(**fields):
    """Return a global config whose docker section sets ``fields``.

    A build is not forced unless ``fields`` says so, and the target platform is
    named, so the builder has none to detect and to warn about.
    """
    defaults = {"force_build_docker_image": False, "target_platform": "linux/amd64"}
    return GlobalConfig(docker=DockerConfig(**{**defaults, **fields}))


@contextlib.contextmanager
def warnings_of(logger):
    """Yield the messages ``logger`` logs at WARNING and above in the block."""
    messages = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: messages.append(record.getMessage())
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        yield messages
    finally:
        logger.setLevel(level)
        logger.removeHandler(handler)


@contextlib.contextmanager
def reset_before_new_returns():
    """Reset the singleton once, just before ``DockerBuilder.__new__`` returns.

    No thread schedule reaches that window reliably, so a line tracer runs the
    reset when this thread reaches the return line. Yields a list that is empty
    until the reset has run.
    """
    code = DockerBuilder.__new__.__code__
    lines, first = inspect.getsourcelines(DockerBuilder.__new__)
    (target,) = {
        number
        for _, number in dis.findlinestarts(code)
        if number and lines[number - first].strip().startswith("return ")
    }
    fired = []

    def trace_line(frame, event, arg):
        if event == "line" and frame.f_lineno == target and not fired:
            fired.append(target)
            DockerBuilder.reset_singleton()
        return trace_line

    def trace_call(frame, event, arg):
        return trace_line if frame.f_code is code else None

    previous = sys.gettrace()
    sys.settrace(trace_call)
    try:
        yield fired
    finally:
        sys.settrace(previous)


def join_started(*threads):
    """Join each thread that was started, and check that it ended."""
    for thread in threads:
        if thread.ident is not None:
            thread.join(timeout=THREAD_TIMEOUT)
    assert not [thread.name for thread in threads if thread.is_alive()]


def test_a_build_whose_image_cache_raised_is_built_again_by_the_next_caller(
    docker_sdk,
):
    """A first build whose image cache raised leaves the builder unbuilt.

    The next caller must build it again and get a builder with its image cache
    and its Docker client, not the half-built one the first build left.
    """
    image_cache = MagicMock(name="image cache")
    cache_class = MagicMock(
        name="DockerImageCache",
        side_effect=[OSError("cache folder cannot be made"), image_cache],
    )

    with patch.object(docker_builder_module, "DockerImageCache", cache_class):
        with pytest.raises(OSError):
            DockerBuilder(build_log_file=False)
        builder = DockerBuilder(build_log_file=False)

    assert getattr(builder, "image_cache", "<missing>") is image_cache
    assert getattr(builder, "client", "<missing>") is docker_sdk.from_env.return_value
    assert cache_class.call_count == 2


@pytest.mark.parametrize(
    "close_error", [None, OSError("connection already gone")], ids=["closes", "raises"]
)
def test_a_rebuild_closes_the_client_the_failed_build_left(docker_sdk, close_error):
    """The caller after a build that failed once connected closes its client.

    The first build raises after it made its Docker client. The next caller
    must close that client and build with one of its own, also when closing
    the first one raises.
    """
    left = MagicMock(name="first client")
    left.close.side_effect = close_error
    kept = MagicMock(name="second client")
    docker_sdk.from_env.side_effect = [left, kept]
    failing_cache = MagicMock(name="first image cache")
    failing_cache.get_cache_stats.side_effect = RuntimeError("stats cannot be read")
    cache_class = MagicMock(
        name="DockerImageCache",
        side_effect=[failing_cache, MagicMock(name="second image cache")],
    )

    with patch.object(docker_builder_module, "DockerImageCache", cache_class):
        with pytest.raises(RuntimeError):
            DockerBuilder(build_log_file=False, global_config=docker_settings())
        left.close.assert_not_called()
        builder = DockerBuilder(build_log_file=False)

    left.close.assert_called_once_with()
    kept.close.assert_not_called()
    assert builder.client is kept


def test_a_second_caller_during_the_build_gets_a_built_builder(docker_sdk):
    """A caller that arrives during the first build gets the finished builder.

    The first build is held while it makes its image cache. The second caller
    must not return before the build ends, must get the first build's image
    cache and Docker client, and must not start a build of its own.
    """
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    image_cache = MagicMock(name="image cache")
    held = held_image_cache(entered, release, image_cache)
    seen = {}
    errors = []

    def first():
        try:
            DockerBuilder(build_log_file=False)
        except Exception as exc:  # asserted empty below
            errors.append(("first", repr(exc)))

    def second():
        try:
            builder = DockerBuilder(build_log_file=False)
            seen["image_cache"] = getattr(builder, "image_cache", "<missing>")
            seen["client"] = getattr(builder, "client", "<missing>")
        except Exception as exc:  # asserted empty below
            errors.append(("second", repr(exc)))
        finally:
            returned.set()

    a = threading.Thread(target=first, daemon=True)
    b = threading.Thread(target=second, daemon=True)
    try:
        with patch.object(docker_builder_module, "DockerImageCache", held):
            a.start()
            assert entered.wait(timeout=THREAD_TIMEOUT)
            b.start()
            returned_during_build = returned.wait(timeout=SECOND_CALLER_GRACE)
            release.set()
            a.join(timeout=THREAD_TIMEOUT)
            b.join(timeout=THREAD_TIMEOUT)
    finally:
        release.set()
        a.join(timeout=THREAD_TIMEOUT)
        b.join(timeout=THREAD_TIMEOUT)
    assert not a.is_alive()
    assert not b.is_alive()

    assert errors == []
    assert returned_during_build is False, seen
    assert seen["image_cache"] is image_cache, seen
    assert seen["client"] is docker_sdk.from_env.return_value, seen
    assert held.call_count == 1


def test_a_caller_waiting_when_a_reset_lands_keeps_the_first_callers_builder(
    docker_sdk,
):
    """A caller waiting for a build that a reset drops does not build it again.

    This guards the mark each object keeps of its own build: a builder that
    read one mark on the class, which the reset clears, would build again. The
    first build is held while it makes its image cache. A second caller
    gets the same object and waits for that build; its constructor call is
    split into ``__new__`` and ``__init__`` so that it surely holds the object
    before the singleton is reset. The build is then let go. The waiting caller
    must update the built object, not build it again: the first caller's
    builder keeps its image cache, and the image cache is made once.
    """
    entered = threading.Event()
    release = threading.Event()
    holds_the_object = threading.Event()
    image_cache = MagicMock(name="image cache")
    held = held_image_cache(entered, release, image_cache)
    got = {}
    errors = []

    def first():
        try:
            got["first"] = DockerBuilder(build_log_file=False)
        except Exception as exc:  # asserted empty below
            errors.append(("first", repr(exc)))

    def waiter():
        try:
            builder = DockerBuilder.__new__(DockerBuilder)
            holds_the_object.set()
            builder.__init__(build_log_file=False)
            got["waiter"] = builder
        except Exception as exc:  # asserted empty below
            errors.append(("waiter", repr(exc)))

    a = threading.Thread(target=first, daemon=True)
    c = threading.Thread(target=waiter, daemon=True)
    try:
        with patch.object(docker_builder_module, "DockerImageCache", held):
            a.start()
            assert entered.wait(timeout=THREAD_TIMEOUT)
            c.start()
            assert holds_the_object.wait(timeout=THREAD_TIMEOUT)
            DockerBuilder.reset_singleton()
            release.set()
            a.join(timeout=THREAD_TIMEOUT)
            c.join(timeout=THREAD_TIMEOUT)
    finally:
        release.set()
        a.join(timeout=THREAD_TIMEOUT)
        c.join(timeout=THREAD_TIMEOUT)
    assert not a.is_alive()
    assert not c.is_alive()

    assert errors == []
    builder = got["first"]
    assert got["waiter"] is builder
    assert builder.image_cache is image_cache
    assert held.call_count == 1


def test_a_reset_during_a_build_leaves_the_next_caller_its_own_build(docker_sdk):
    """A caller after a reset made during a build builds an instance of its own.

    The first build is held while it makes its image cache, and the singleton
    is reset. A new caller then waits for the held build to end. It must get a
    new object, built with an image cache of its own, and the first caller
    must keep the object its build made.
    """
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    first_cache = MagicMock(name="first image cache")
    second_cache = MagicMock(name="second image cache")
    held = held_image_cache(entered, release, first_cache)
    hold_first_build = held.side_effect
    got = {}
    errors = []

    def one_cache_per_build(*args, **kwargs):
        if held.call_count == 1:
            return hold_first_build(*args, **kwargs)
        return second_cache

    held.side_effect = one_cache_per_build

    def ask(name):
        try:
            got[name] = DockerBuilder(build_log_file=False)
        except Exception as exc:  # asserted empty below
            errors.append((name, repr(exc)))

    def ask_after_the_reset():
        ask("second")
        returned.set()

    a = threading.Thread(target=ask, args=("first",), daemon=True)
    b = threading.Thread(target=ask_after_the_reset, daemon=True)
    try:
        with patch.object(docker_builder_module, "DockerImageCache", held):
            a.start()
            assert entered.wait(timeout=THREAD_TIMEOUT)
            DockerBuilder.reset_singleton()
            b.start()
            returned_during_build = returned.wait(timeout=SECOND_CALLER_GRACE)
            release.set()
            join_started(a, b)
    finally:
        release.set()
        join_started(a, b)

    assert errors == []
    assert returned_during_build is False
    assert got["second"] is not got["first"]
    assert got["first"].image_cache is first_cache
    assert got["second"].image_cache is second_cache
    assert held.call_count == 2
    assert DockerBuilder.get_instance() is got["second"]


def test_two_first_callers_make_one_instance():
    """A caller that arrives while ``__new__`` makes the instance gets that one.

    A subclass puts a slow base last, so ``DockerBuilder.__new__`` reaches it
    through ``super()`` and the first caller is held between its read of the
    singleton and its write. The second caller must wait and get the first
    caller's object, not make a second one.
    """
    making = threading.Event()
    release = threading.Event()
    made = []
    got = []

    class SlowBase:
        def __new__(cls):
            made.append(threading.current_thread().name)
            making.set()
            release.wait(timeout=THREAD_TIMEOUT)
            return object.__new__(cls)

    class SlowlyMade(DockerBuilder, SlowBase):
        """A DockerBuilder whose instance takes until ``release`` to make."""

    def ask():
        got.append(SlowlyMade.__new__(SlowlyMade))

    a = threading.Thread(target=ask, name="first", daemon=True)
    b = threading.Thread(target=ask, name="second", daemon=True)
    try:
        a.start()
        assert making.wait(timeout=THREAD_TIMEOUT)
        b.start()
        b.join(timeout=SECOND_CALLER_GRACE)
    finally:
        release.set()
        join_started(a, b)

    assert made == ["first"]
    assert len(got) == 2
    assert got[0] is got[1]


def test_a_reset_just_before_the_constructor_returns_still_gives_a_builder(docker_sdk):
    """A reset that lands as ``__new__`` returns does not make the call return None.

    The call must still give the object ``__new__`` made, built by its own
    ``__init__``.
    """
    image_cache = MagicMock(name="image cache")
    cache_class = MagicMock(name="DockerImageCache", return_value=image_cache)

    with (
        patch.object(docker_builder_module, "DockerImageCache", cache_class),
        reset_before_new_returns() as fired,
    ):
        builder = DockerBuilder(build_log_file=False)

    assert fired
    assert builder is not None
    assert builder.image_cache is image_cache


def test_a_hung_docker_command_line_holds_no_caller_past_its_limit(
    docker_sdk, monkeypatch
):
    """``docker context inspect`` gets 10 seconds, then the default socket is used.

    With DOCKER_HOST unset the builder asks the docker command line for the
    host while other callers wait for the build. The stand-in never answers:
    given a time limit it reports that the limit passed, given none it blocks.
    Both callers must get the builder, on the default socket, with a WARNING
    that names the limit and the socket.
    """
    monkeypatch.delenv("DOCKER_HOST")
    inspecting = threading.Event()
    release = threading.Event()
    second_returned = threading.Event()
    limits = []
    got = {}
    errors = []

    def hung_docker(cmd, *args, timeout=None, **kwargs):
        if cmd[:3] != ["docker", "context", "inspect"]:
            return failing_command(cmd)
        limits.append(timeout)
        inspecting.set()
        if timeout is not None:
            raise subprocess.TimeoutExpired(cmd, timeout)
        release.wait()
        return failing_command(cmd)

    monkeypatch.setattr(subprocess, "run", hung_docker)

    def ask(name):
        try:
            got[name] = DockerBuilder(build_log_file=False)
        except Exception as exc:  # asserted empty below
            errors.append((name, repr(exc)))

    def ask_second():
        ask("second")
        second_returned.set()

    a = threading.Thread(target=ask, args=("first",), daemon=True)
    b = threading.Thread(target=ask_second, daemon=True)
    try:
        with (
            patch.object(docker_builder_module, "DockerImageCache", MagicMock()),
            warnings_of(context_helper.logger) as warned,
        ):
            a.start()
            assert inspecting.wait(timeout=THREAD_TIMEOUT)
            b.start()
            second_got_an_answer = second_returned.wait(timeout=THREAD_TIMEOUT)
            release.set()
            join_started(a, b)
    finally:
        release.set()
        join_started(a, b)

    assert errors == []
    assert second_got_an_answer is True
    assert got["second"] is got["first"]
    assert limits == [10]
    assert os.environ["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert len(warned) == 1
    assert "10 seconds" in warned[0]
    assert "unix:///var/run/docker.sock" in warned[0]


@pytest.mark.parametrize(
    "fields",
    [{}, {"force_build_docker_image": True}, {"no_docker_cache": True}],
    ids=["not-forced", "forced", "no-docker-cache"],
)
def test_the_image_cache_gets_the_client_of_every_connected_first_build(
    build, docker_sdk, fields
):
    """The image cache can ask the daemon, whether or not builds are forced.

    The plugin manager's image check passes no client of its own, so without
    this one it would log an ERROR for an image that exists. The statistics of
    the image cache are logged only when the config forces no build, and the
    Docker registry is not loaded before a built image is listed. Every builder
    logs through the same logger, so the one of a builder made before the
    case's own shows what the case's logs.
    """
    logger = build().logger
    DockerBuilder.reset_singleton()
    image_cache = MagicMock(name="image cache")
    cache_class = MagicMock(name="DockerImageCache", return_value=image_cache)

    with (
        patch.object(docker_builder_module, "DockerImageCache", cache_class),
        patch.object(logger, "info") as info,
    ):
        builder = DockerBuilder.get_instance(global_config=docker_settings(**fields))

    image_cache.set_docker_client.assert_called_once_with(
        docker_sdk.from_env.return_value
    )
    assert image_cache.get_cache_stats.called is (not fields)
    assert builder.logger is logger
    logged = [call.args[0] for call in info.call_args_list]
    assert "Connected to Docker daemon successfully." in logged
    assert not [x for x in logged if x.startswith("Docker registry loaded with")]


@pytest.mark.parametrize("logged", [False, True])
def test_build_log_files_follow_the_config_a_later_call_gives(build, logged):
    """A config's log_docker_image_build decides, and a call without one keeps it.

    The builder is first built with build logs off and no config, as the
    plugin manager of a run builds it before the config is read.
    """
    builder = build(build_log_file=False)
    build()
    assert builder.build_log_file is False

    build(global_config=docker_settings(log_docker_image_build=logged))
    assert builder.build_log_file is logged

    build()
    assert builder.build_log_file is logged

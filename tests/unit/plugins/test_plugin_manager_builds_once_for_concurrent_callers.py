"""A plugin manager asked for while it is being built waits for the build.

PluginManager is a singleton: every caller gets the same instance, and only the
first caller builds it. These cases hold the first build inside
``DockerBuilder.get_instance`` and check what a second caller gets, what the
caller after a failed first build gets, that a reset made during a build
returns without waiting for it, what the caller after such a reset gets, and
what a caller already waiting for the build when the reset lands does to the
first caller's manager. Two cases reset the singleton from a line tracer at one
line of the constructor, a window no thread schedule reaches reliably: just
before ``__new__`` returns, and just before the build sets the class's flag.
DockerBuilder is replaced in the plugin manager's module, so no case reaches a
Docker daemon.
"""

import contextlib
import dis
import inspect
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

import panther.plugins.plugin_manager as plugin_manager_module
from panther.plugins.plugin_manager import PluginManager

#: How long a case waits for a thread it expects to finish.
THREAD_TIMEOUT = 10
#: How long the first build is held for a second caller that returns early.
SECOND_CALLER_GRACE = 2
#: How long a reset made during a held build may take to return.
RESET_GRACE = 2


@pytest.fixture(autouse=True)
def fresh_plugin_manager():
    """Give each case a singleton that no other case built."""
    PluginManager.reset_singleton()
    yield
    PluginManager.reset_singleton()


def held_docker_builder(entered, release, builder):
    """Return a DockerBuilder stand-in whose get_instance waits for ``release``.

    Args:
        entered: Set when the build reaches get_instance.
        release: The build leaves get_instance once this is set.
        builder: What get_instance returns.

    Returns:
        A mock standing in for the DockerBuilder class.
    """

    def get_instance(*args, **kwargs):
        entered.set()
        release.wait(timeout=THREAD_TIMEOUT)
        return builder

    fake = MagicMock(name="DockerBuilder")
    fake.get_instance.side_effect = get_instance
    return fake


def join_if_started(thread):
    """Join ``thread`` if it was started; an assertion before its start failed."""
    if thread.ident is not None:
        thread.join(timeout=THREAD_TIMEOUT)


def source_line(function, start):
    """Return the one line of ``function``'s code that starts with ``start``.

    Only lines that run are read, so a docstring or comment never matches.
    """
    lines, first = inspect.getsourcelines(function)
    runs = {line for _, line in dis.findlinestarts(function.__code__)}
    found = [
        first + i
        for i, line in enumerate(lines)
        if first + i in runs and line.strip().startswith(start)
    ]
    assert len(found) == 1, (function.__qualname__, start, found)
    return found[0]


@contextlib.contextmanager
def reset_on_reaching(function, start):
    """Reset the singleton once, when this thread reaches a line of ``function``.

    The reset runs before the line whose text starts with ``start`` runs.
    Yields a list that holds that line's number once the reset has run.
    """
    code = function.__code__
    target = source_line(function, start)
    fired = []

    def trace_line(frame, event, arg):
        if event == "line" and frame.f_lineno == target and not fired:
            fired.append(target)
            PluginManager.reset_singleton()
        return trace_line

    def trace_call(frame, event, arg):
        return trace_line if frame.f_code is code else None

    previous = sys.gettrace()
    sys.settrace(trace_call)
    try:
        yield fired
    finally:
        sys.settrace(previous)


def test_a_second_caller_during_init_gets_a_built_manager(tmp_path):
    """A caller that arrives during the first build gets the finished manager.

    The first build is held inside get_instance. The second caller must not
    return before the build ends, must get the first build's Docker builder and
    plugin folders, must find the build's plugin discovery finished, and must
    not start a build of its own.
    """
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    builder = MagicMock(name="builder")
    held = held_docker_builder(entered, release, builder)
    real_discover = PluginManager.discover_plugins
    finished_discoveries = []
    seen = {}
    errors = []

    def counted_discover(self, *args, **kwargs):
        result = real_discover(self, *args, **kwargs)
        finished_discoveries.append(threading.current_thread().name)
        return result

    def first():
        try:
            PluginManager(
                plugin_directories=[str(tmp_path)],
                event_manager=MagicMock(),
                enable_cache=False,
            )
        except Exception as exc:  # asserted empty below
            errors.append(("first", repr(exc)))

    def second():
        try:
            manager = PluginManager()
            seen["discoveries"] = len(finished_discoveries)
            seen["builder"] = getattr(manager, "docker_builder", "<missing>")
            seen["dirs"] = getattr(manager, "plugin_directories", "<missing>")
        except Exception as exc:  # asserted empty below
            errors.append(("second", repr(exc)))
        finally:
            returned.set()

    a = threading.Thread(target=first, daemon=True)
    b = threading.Thread(target=second, daemon=True)
    try:
        with (
            patch.object(plugin_manager_module, "DockerBuilder", held),
            patch.object(PluginManager, "discover_plugins", counted_discover),
        ):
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
        join_if_started(b)
    assert not a.is_alive()
    assert not b.is_alive()

    assert errors == []
    assert returned_during_build is False, seen
    assert seen["discoveries"] == 1, seen
    assert seen["builder"] is builder, seen
    assert seen["dirs"] == [str(tmp_path)], seen
    assert held.get_instance.call_count == 1


def test_a_failed_init_is_retried_by_the_next_caller(tmp_path):
    """A first build that raised leaves the manager unbuilt, so the next builds it."""
    builder = MagicMock(name="builder")
    failing = MagicMock(name="DockerBuilder")
    failing.get_instance.side_effect = Exception("Docker daemon not running")
    working = MagicMock(name="DockerBuilder")
    working.get_instance.return_value = builder

    with patch.object(plugin_manager_module, "DockerBuilder", failing):
        with pytest.raises(RuntimeError):
            PluginManager(
                plugin_directories=[str(tmp_path)],
                event_manager=MagicMock(),
                enable_cache=False,
            )
    with patch.object(plugin_manager_module, "DockerBuilder", working):
        manager = PluginManager(
            plugin_directories=[str(tmp_path)],
            event_manager=MagicMock(),
            enable_cache=False,
        )

    assert manager.docker_builder is builder
    assert working.get_instance.call_count == 1


def test_a_build_whose_discovery_raised_is_retried_by_the_next_caller(tmp_path):
    """A first build whose plugin discovery raised is built again, discovery too.

    Discovery is the build's last step before the manager is marked built, so
    a discovery that raises must leave the manager unbuilt.
    """
    builder = MagicMock(name="builder")
    docker_builder = MagicMock(name="DockerBuilder")
    docker_builder.get_instance.return_value = builder
    real_discover = PluginManager.discover_plugins
    discoveries = []

    def discover_failing_once(self, *args, **kwargs):
        discoveries.append(len(discoveries) + 1)
        if len(discoveries) == 1:
            raise OSError("plugin folder cannot be read")
        return real_discover(self, *args, **kwargs)

    with (
        patch.object(plugin_manager_module, "DockerBuilder", docker_builder),
        patch.object(PluginManager, "discover_plugins", discover_failing_once),
    ):
        with pytest.raises(OSError):
            PluginManager(
                plugin_directories=[str(tmp_path)],
                event_manager=MagicMock(),
                enable_cache=False,
            )
        manager = PluginManager(
            plugin_directories=[str(tmp_path)],
            event_manager=MagicMock(),
            enable_cache=False,
        )

    assert discoveries == [1, 2]
    assert docker_builder.get_instance.call_count == 2
    assert manager.docker_builder is builder


def test_a_reset_during_a_build_leaves_the_next_caller_its_own_build(tmp_path):
    """A reset_singleton() made while a build runs does not mark a later one built.

    The first build is held inside get_instance while the singleton is reset,
    and the reset must return while the build is still held: it does not wait
    for a build in progress. The build is then let go. The next caller gets a
    new instance, which it must build itself rather than take for built.
    """
    entered = threading.Event()
    release = threading.Event()
    first_builder = MagicMock(name="first builder")
    second_builder = MagicMock(name="second builder")
    held = held_docker_builder(entered, release, first_builder)
    working = MagicMock(name="DockerBuilder")
    working.get_instance.return_value = second_builder
    errors = []

    def first():
        try:
            PluginManager(
                plugin_directories=[str(tmp_path)],
                event_manager=MagicMock(),
                enable_cache=False,
            )
        except Exception as exc:  # asserted empty below
            errors.append(repr(exc))

    a = threading.Thread(target=first, daemon=True)
    resetter = threading.Thread(target=PluginManager.reset_singleton, daemon=True)
    try:
        with patch.object(plugin_manager_module, "DockerBuilder", held):
            a.start()
            assert entered.wait(timeout=THREAD_TIMEOUT)
            resetter.start()
            resetter.join(timeout=RESET_GRACE)
            reset_returned_during_build = not resetter.is_alive()
            release.set()
            a.join(timeout=THREAD_TIMEOUT)
    finally:
        release.set()
        a.join(timeout=THREAD_TIMEOUT)
        join_if_started(resetter)
    assert not a.is_alive()
    assert not resetter.is_alive()
    assert errors == []
    assert reset_returned_during_build is True

    with patch.object(plugin_manager_module, "DockerBuilder", working):
        manager = PluginManager(
            plugin_directories=[str(tmp_path)],
            event_manager=MagicMock(),
            enable_cache=False,
        )

    assert manager.docker_builder is second_builder
    assert working.get_instance.call_count == 1


def test_a_caller_waiting_when_a_reset_lands_keeps_the_first_callers_manager(
    tmp_path,
):
    """A caller waiting for a build that a reset drops does not build it again.

    The first build is held inside get_instance. A second caller, with no
    arguments, gets the same object and waits for that build; its constructor
    call is split into ``__new__`` and ``__init__`` so that it surely holds
    the object before the singleton is reset. The build is then let go. The
    waiting caller must update the built object, not build it again: the first
    caller's manager keeps its plugin folders, its event manager and its
    Docker builder, and get_instance runs once.
    """
    entered = threading.Event()
    release = threading.Event()
    holds_the_object = threading.Event()
    first_builder = MagicMock(name="first builder")
    held = held_docker_builder(entered, release, first_builder)
    first_events = MagicMock(name="first caller's event manager")
    got = {}
    errors = []

    def first():
        try:
            got["first"] = PluginManager(
                plugin_directories=[str(tmp_path)],
                event_manager=first_events,
                enable_cache=False,
            )
        except Exception as exc:  # asserted empty below
            errors.append(("first", repr(exc)))

    def waiter():
        try:
            manager = PluginManager.__new__(PluginManager)
            holds_the_object.set()
            manager.__init__()
            got["waiter"] = manager
        except Exception as exc:  # asserted empty below
            errors.append(("waiter", repr(exc)))

    a = threading.Thread(target=first, daemon=True)
    c = threading.Thread(target=waiter, daemon=True)
    try:
        with patch.object(plugin_manager_module, "DockerBuilder", held):
            a.start()
            assert entered.wait(timeout=THREAD_TIMEOUT)
            c.start()
            assert holds_the_object.wait(timeout=THREAD_TIMEOUT)
            PluginManager.reset_singleton()
            release.set()
            a.join(timeout=THREAD_TIMEOUT)
            c.join(timeout=THREAD_TIMEOUT)
    finally:
        release.set()
        a.join(timeout=THREAD_TIMEOUT)
        join_if_started(c)
    assert not a.is_alive()
    assert not c.is_alive()

    assert errors == []
    manager = got["first"]
    assert got["waiter"] is manager
    assert manager.plugin_directories == [str(tmp_path)]
    assert manager.event_manager is first_events
    assert manager.docker_builder is first_builder
    assert held.get_instance.call_count == 1


def test_a_listing_after_a_reset_during_a_build_builds_the_new_manager(tmp_path):
    """A build a reset dropped does not mark the next, unbuilt instance built.

    The first build is held, the singleton is reset, and the build is let go.
    A new instance is then registered but not yet built, as a caller between
    ``__new__`` and ``__init__`` leaves it. The web UI's plugin listing, which
    takes a manager marked built as it is, must build that instance instead
    of listing from it.
    """
    from panther.webapp.services.plugin_service import PluginService

    entered = threading.Event()
    release = threading.Event()
    held = held_docker_builder(entered, release, MagicMock(name="first builder"))
    second_builder = MagicMock(name="second builder")
    working = MagicMock(name="DockerBuilder")
    working.get_instance.return_value = second_builder
    errors = []

    def first():
        try:
            PluginManager(
                plugin_directories=[str(tmp_path)],
                event_manager=MagicMock(),
                enable_cache=False,
            )
        except Exception as exc:  # asserted empty below
            errors.append(repr(exc))

    a = threading.Thread(target=first, daemon=True)
    try:
        with patch.object(plugin_manager_module, "DockerBuilder", held):
            a.start()
            assert entered.wait(timeout=THREAD_TIMEOUT)
            PluginManager.reset_singleton()
            release.set()
            a.join(timeout=THREAD_TIMEOUT)
    finally:
        release.set()
        a.join(timeout=THREAD_TIMEOUT)
    assert not a.is_alive()
    assert errors == []

    unbuilt = PluginManager.__new__(PluginManager)
    with (
        patch.object(plugin_manager_module, "DockerBuilder", working),
        patch.object(plugin_manager_module, "EventManager", MagicMock()),
    ):
        PluginService().list_plugins()

    assert getattr(unbuilt, "docker_builder", "<missing>") is second_builder


def test_a_reset_just_before_the_constructor_returns_still_gives_a_manager(tmp_path):
    """A reset that lands as ``__new__`` returns does not make the call return None.

    The reset runs just before ``__new__``'s return line. The call must still
    give the object ``__new__`` made, built by its own ``__init__``.
    """
    builder = MagicMock(name="builder")
    working = MagicMock(name="DockerBuilder")
    working.get_instance.return_value = builder

    with (
        patch.object(plugin_manager_module, "DockerBuilder", working),
        reset_on_reaching(PluginManager.__new__, "return ") as fired,
    ):
        manager = PluginManager(
            plugin_directories=[str(tmp_path)],
            event_manager=MagicMock(),
            enable_cache=False,
        )

    assert fired
    assert manager is not None
    assert manager.docker_builder is builder
    assert manager.plugin_directories == [str(tmp_path)]


def test_a_reset_just_before_the_flag_is_set_leaves_the_next_caller_a_build(
    tmp_path,
):
    """A reset that lands as a build sets the class's flag leaves the next one a build.

    The reset runs just before the build sets the class's flag, after the
    build found its object still registered, so the flag is left set with no
    instance. The next caller, with folders of its own, gets a new object
    and must build it rather than update it as if it were built.
    """
    first_builder = MagicMock(name="first builder")
    second_builder = MagicMock(name="second builder")
    first_docker = MagicMock(name="DockerBuilder")
    first_docker.get_instance.return_value = first_builder
    second_docker = MagicMock(name="DockerBuilder")
    second_docker.get_instance.return_value = second_builder

    with (
        patch.object(plugin_manager_module, "DockerBuilder", first_docker),
        reset_on_reaching(
            PluginManager.__init__, "self.__class__._initialized = True"
        ) as fired,
    ):
        first = PluginManager(
            plugin_directories=[str(tmp_path)],
            event_manager=MagicMock(),
            enable_cache=False,
        )
    assert fired

    (tmp_path / "next").mkdir()
    next_dirs = [str(tmp_path / "next")]
    with patch.object(plugin_manager_module, "DockerBuilder", second_docker):
        manager = PluginManager(
            plugin_directories=next_dirs,
            event_manager=MagicMock(),
            enable_cache=False,
        )

    assert manager is not first
    assert manager.docker_builder is second_builder
    assert manager.plugin_directories == next_dirs
    assert second_docker.get_instance.call_count == 1

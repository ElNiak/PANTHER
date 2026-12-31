"""The feature registry's detector reads its tables without the registry's lock.

The file's name predates the lock-free lookups: the detector once read its
tables under the registry's lock, and reads them without it now.

``detect_feature`` runs whenever a logger is created and on every record the log
statistics count, while the ``feature_logger`` decorator in a plugin's import may
register a feature on another thread. The detector looks a name up in the direct
mappings with one dictionary lookup and walks a copy of the pattern tables that
every registration of patterns, and a reset, builds under the lock and replaces
whole, so it never takes the lock. A registration in the middle of a lookup cannot
change a table the detector is walking, and need not wait for the match to end; a
lookup need not wait for a registration in progress either. The statistics
collector and handler ask the detector while they hold their own locks, so a
signal handler that reads the statistics or logs in the middle of a lookup
returns, even while another thread is recording a log message. A registration logs
only after it lets go of the lock, so a handler its log reaches can list the
features, which takes the lock. A registration that raises part-way leaves the
detector matching the patterns it had added, and a module registration that raises
maps no name. A reset leaves the detector nothing to match, and one lookup during a
reset gives the answer from before it or the one from after it. The registry sets
itself up once, under its lock, so two first constructions at once share one set of
tables; asking for it after that takes no lock.

A registration's log line names the patterns it was given. The ``feature_logger``
decorator maps a class's full name to the feature, and leaves its bare name out.

A test whose docstring starts with "A guard" keeps a part of this design in place;
it proves no fix, and its docstring names the change that fails it.
"""

import importlib.util
import logging
import logging.handlers
import threading

import pytest

from panther.core.utils import log_statistics_collector, log_statistics_handler
from panther.core.utils.feature_logger_mixin import FeatureLoggerMixin
from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_handler import LogStatisticsHandler

# A name that holds no pattern the registry registers, so the detector walks
# every primary pattern and then every fallback pattern.
UNMATCHED_NAME = "zz.qq"

# Seconds to wait for a registration on another thread, or for a watched lock.
WRITER_WAIT = 5.0


def drop_logger(name):
    """Take a logger out of logging's table and close its own handlers.

    The statistics handler every logger shares is removed but not closed: closing
    it would stop the statistics of every other logger.

    Args:
        name: The logger's name, or that of a missing parent logging keeps an
            entry for, which has no handler.
    """
    dropped = logging.Logger.manager.loggerDict.pop(name, None)
    for handler in list(getattr(dropped, "handlers", ())):
        dropped.removeHandler(handler)
        if not getattr(handler, "_panther_shared", False):
            handler.close()


@pytest.fixture
def registry_module():
    """Yield a fresh copy of the registry's module, as a new import builds it.

    The shared registry also holds any feature a test registered earlier in the
    same process; a fresh copy of the module holds only the features PANTHER
    registers, and the features a test registers leave with it. The logger the
    copy creates is dropped afterwards.
    """
    source = importlib.util.find_spec("panther.core.utils.feature_registry").origin
    name = "feature_registry_reads_its_tables_under_its_lock"
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    drop_logger(name)


@pytest.fixture
def registry_and_logger(registry_module):
    """Return the fresh copy's registry and its logger."""
    return registry_module.feature_registry, logging.getLogger(registry_module.__name__)


class NameThatRegistersMidLookup(str):
    """A lower-case module name that registers on another thread mid-lookup.

    The first time the detector looks for one of the trigger patterns in this
    name, a registration starts on another thread, and the lookup waits for it
    to finish before it goes on; ``finished_mid_lookup`` says whether it did.
    """

    def __new__(cls, text, trigger_patterns, register):
        """Build the name.

        Args:
            text: The name, already in lower case.
            trigger_patterns: The patterns whose lookup starts the registration.
            register: The registration to run on another thread.

        Returns:
            The name.
        """
        name = super().__new__(cls, text)
        name.trigger_patterns = trigger_patterns
        name.register = register
        name.writer = None
        name.finished_mid_lookup = False
        return name

    def lower(self):
        """Return the name itself, which is already in lower case."""
        return self

    def __contains__(self, pattern):
        """Report whether the pattern is in the name, registering on the first trigger.

        Args:
            pattern: The pattern the detector looks for.

        Returns:
            Whether the pattern is part of the name.
        """
        if self.writer is None and pattern in self.trigger_patterns:
            self.writer = threading.Thread(target=self.register, daemon=True)
            self.writer.start()
            self.writer.join(timeout=WRITER_WAIT)
            self.finished_mid_lookup = not self.writer.is_alive()
        return str.__contains__(self, pattern)


# (case id, patterns whose lookup starts the registration, registration
# arguments, a name the registration makes the detector map to its feature):
# each registration changes the table, or the pattern set, the detector is
# walking when it starts.
REGISTRATIONS_MID_LOOKUP = [
    (
        "a new feature while the primary patterns are walked",
        ("command", "cmd", "processor"),
        {"feature": "zz_new_feature", "module_patterns": ["zz_new_word"]},
        "panther.zz_new_word",
    ),
    (
        "a new pattern of the feature whose patterns are walked",
        ("command", "cmd", "processor"),
        {"feature": "command_generation", "module_patterns": ["zz_extra_word"]},
        "panther.zz_extra_word",
    ),
    (
        "a new fallback feature while the fallback patterns are walked",
        ("http",),
        {
            "feature": "zz_new_fallback",
            "module_patterns": ["zz_fallback_word"],
            "fallback": True,
        },
        "panther.zz_fallback_word",
    ),
]


@pytest.mark.parametrize(
    "trigger_patterns, registration, registered_name",
    [case[1:] for case in REGISTRATIONS_MID_LOOKUP],
    ids=[case[0] for case in REGISTRATIONS_MID_LOOKUP],
)
def test_a_registration_mid_lookup_leaves_the_lookup_whole(
    registry_and_logger, trigger_patterns, registration, registered_name
):
    """A registration on another thread during a lookup neither breaks nor waits."""
    registry, _ = registry_and_logger
    name = NameThatRegistersMidLookup(
        UNMATCHED_NAME,
        trigger_patterns,
        lambda: registry.register_feature(**registration),
    )

    assert registry.detect_feature(name) is None

    assert name.writer is not None, "the lookup never reached a trigger pattern"
    assert name.finished_mid_lookup, "the registration waited for the match"
    assert registry.detect_feature(registered_name) == registration["feature"]


class FeatureListingHandler(logging.Handler):
    """A handler that lists the registry's features for every record it is given."""

    def __init__(self, registry):
        """Keep the registry to ask.

        Args:
            registry: The feature registry the handler asks.
        """
        super().__init__(level=logging.DEBUG)
        self.registry = registry
        self.listed = []

    def emit(self, record):
        """Record the features the registry lists, or None if the listing waits.

        Listing the features takes the registry's lock. A listing on the thread
        that logs the record would never return if the registration still held
        the lock, so it runs on its own thread, for at most WRITER_WAIT.

        Args:
            record: The log record.
        """
        found = []
        listing = threading.Thread(
            target=lambda: found.append(self.registry.features()), daemon=True
        )
        listing.start()
        listing.join(timeout=WRITER_WAIT)
        self.listed.append(found[0] if found else None)


# (case id, registration to run on the registry it is given)
WRITERS = [
    (
        "register_feature",
        lambda registry: registry.register_feature("zz_new_feature", ["zz_new_word"]),
    ),
    (
        "register_module",
        lambda registry: registry.register_module(
            "panther.zz_module", "zz_new_feature"
        ),
    ),
]


@pytest.mark.parametrize(
    "register", [case[1] for case in WRITERS], ids=[case[0] for case in WRITERS]
)
def test_a_registration_logs_with_the_registry_free_to_read(
    registry_and_logger, register
):
    """A guard: a handler a registration's log reaches can list the features.

    A registration that logs while it holds the registry's lock fails it.
    """
    registry, copy_logger = registry_and_logger
    handler = FeatureListingHandler(registry)
    copy_logger.addHandler(handler)
    copy_logger.setLevel(logging.DEBUG)

    register(registry)

    assert len(handler.listed) == 1
    assert handler.listed[0] is not None, "the listing waited for the registration"
    assert "zz_new_feature" in handler.listed[0]


# (case id, what gives the patterns, the patterns as the log line names them)
PATTERNS_GIVEN = [
    (
        "a generator",
        lambda: (word for word in ("ZZ_One", "zz_two")),
        "['ZZ_One', 'zz_two']",
    ),
    ("a list", lambda: ["ZZ_One", "zz_two"], "['ZZ_One', 'zz_two']"),
    ("one text", lambda: "ZZ_One", "['ZZ_One']"),
]


@pytest.mark.parametrize(
    "patterns, named",
    [case[1:] for case in PATTERNS_GIVEN],
    ids=[case[0] for case in PATTERNS_GIVEN],
)
def test_a_registration_logs_the_patterns_it_was_given(
    registry_and_logger, patterns, named
):
    """The debug line names each pattern as given, also when a generator gave them."""
    registry, copy_logger = registry_and_logger
    handler = logging.handlers.BufferingHandler(capacity=10)
    copy_logger.addHandler(handler)
    copy_logger.setLevel(logging.DEBUG)

    registry.register_feature("zz_new_feature", patterns())

    assert [record.getMessage() for record in handler.buffer] == [
        f"Registered feature 'zz_new_feature' with patterns: {named}"
    ]


class PatternSourceError(Exception):
    """The error of a pattern source that fails after its first pattern."""


def patterns_that_fail_after_one():
    """Yield one pattern, then fail.

    Yields:
        The pattern.

    Raises:
        PatternSourceError: When a second pattern is asked for.
    """
    yield "zz_good_word"
    raise PatternSourceError


# (case id, what gives the registration's arguments, the error it raises): each
# registration adds the pattern "zz_good_word" before it raises.
REGISTRATIONS_THAT_RAISE = [
    (
        "a pattern that is not text",
        lambda: {"module_patterns": ["zz_good_word", None]},
        AttributeError,
    ),
    (
        "a pattern source that fails",
        lambda: {"module_patterns": patterns_that_fail_after_one()},
        PatternSourceError,
    ),
    (
        "a module name that is not text",
        lambda: {"module_patterns": ["zz_good_word"], "module_name": 5},
        AttributeError,
    ),
]


@pytest.mark.parametrize("fallback", [False, True], ids=["primary", "fallback"])
@pytest.mark.parametrize(
    "arguments, error",
    [case[1:] for case in REGISTRATIONS_THAT_RAISE],
    ids=[case[0] for case in REGISTRATIONS_THAT_RAISE],
)
def test_a_registration_that_raises_part_way_is_matched_as_far_as_it_went(
    registry_and_logger, arguments, error, fallback
):
    """The detector matches the patterns a registration added before it raised."""
    registry, _ = registry_and_logger

    with pytest.raises(error):
        registry.register_feature("zz_partial", fallback=fallback, **arguments())

    assert "zz_partial" in registry.features()
    assert registry.detect_feature("panther.zz_good_word") == "zz_partial"


def test_a_module_registration_that_raises_maps_no_name(registry_and_logger):
    """A name registered for a feature that cannot be listed is not mapped to it."""
    registry, _ = registry_and_logger

    with pytest.raises(TypeError):
        registry.register_module(UNMATCHED_NAME, ["zz_unhashable"])

    assert registry.detect_feature(UNMATCHED_NAME) is None


# (case id, a module name, the error its registration raises)
NAMES_THAT_RAISE = [
    ("a name that cannot be lowered", 5, AttributeError),
    ("a name that cannot be hashed", bytearray(b"ZZ.QQ"), TypeError),
]


@pytest.mark.parametrize(
    "module_name, error",
    [case[1:] for case in NAMES_THAT_RAISE],
    ids=[case[0] for case in NAMES_THAT_RAISE],
)
def test_a_module_name_that_raises_lists_no_feature(
    registry_and_logger, module_name, error
):
    """A guard: a module name that raises leaves the features as they were.

    A registration that lists the feature before it lowers and hashes the name
    fails it.
    """
    registry, _ = registry_and_logger
    before = registry.features()

    with pytest.raises(error):
        registry.register_module(module_name, "zz_new_feature")

    assert registry.features() == before


class WatchedLock:
    """A plain lock that says when one thread asks for it, and bounds every wait.

    A request that waits longer than WRITER_WAIT raises, so a thread that asks
    for the lock it already holds ends instead of waiting for ever. A test can
    note what happens under the lock in ``steps``, where each release is noted.
    It can stand for a logging handler's lock, which logging takes by its methods
    or as a context, by Python version.
    """

    def __init__(self):
        """Watch no thread until ``watched_thread`` is set."""
        self._lock = threading.Lock()
        self.watched_thread = None
        self.asked = threading.Event()
        self.steps = []

    def acquire(self):
        """Say that the watched thread asks, then take the lock.

        Raises:
            TimeoutError: If the lock is not free within WRITER_WAIT.
        """
        if threading.current_thread() is self.watched_thread:
            self.asked.set()
        if not self._lock.acquire(timeout=WRITER_WAIT):
            raise TimeoutError("the registry's lock was not free in time")

    def release(self):
        """Note the release, then let go of the lock."""
        self.steps.append("released")
        self._lock.release()

    def __enter__(self):
        """Take the lock, as ``acquire`` does."""
        self.acquire()

    def __exit__(self, *exc_info):
        """Let go of the lock, as ``release`` does.

        Args:
            *exc_info: The error the block raised, if any, which goes on.
        """
        self.release()


# (case id, whether setting this attribute to this value is the moment of the
# first construction at which the second one starts)
SECOND_CONSTRUCTIONS = [
    (
        "before the first table is set",
        lambda name, value: isinstance(value, dict),
    ),
    (
        "before the published instance has its own flag",
        lambda name, value: name == "_initialized" and value is False,
    ),
]


@pytest.mark.parametrize(
    "starts_the_second",
    [case[1] for case in SECOND_CONSTRUCTIONS],
    ids=[case[0] for case in SECOND_CONSTRUCTIONS],
)
def test_two_first_constructions_at_once_keep_each_others_registrations(
    registry_and_logger, starts_the_second
):
    """Two first constructions at once set the tables once, and both can register.

    The first construction, on this thread, starts a second one on another
    thread and goes on once that one asks for the lock, or has ended. Each
    registers a feature once it has its registry; the second one looks a name
    up first, which takes no lock. A set-up without the lock, or one that does
    not check again once it holds the lock, sets the tables twice. A class
    without a flag of its own makes the second construction raise when it meets
    an instance that has none yet. Setting the flag is the last thing the set-up
    does under the lock, since a call that finds it set takes no lock.
    """
    registry, _ = registry_and_logger
    lock = WatchedLock()
    seconds = []
    asked_or_ended = []
    errors = []
    tables_set = []

    def construct_and_register():
        try:
            second_registry = FirstConstructionMeetsASecond()
            second_registry.detect_feature(UNMATCHED_NAME)
            second_registry.register_feature("zz_second_feature", ["zz_second_word"])
        except Exception as error:
            errors.append(error)
        finally:
            lock.asked.set()

    class FirstConstructionMeetsASecond(type(registry)):
        """A registry not constructed yet, whose construction starts a second one."""

        _instance = None
        _lock = lock

        def __setattr__(self, name, value):
            """Start the second construction at its moment, and note what is set.

            Args:
                name: The attribute to set.
                value: The value to set it to.
            """
            if not seconds and starts_the_second(name, value):
                second = threading.Thread(target=construct_and_register, daemon=True)
                seconds.append(second)
                lock.watched_thread = second
                second.start()
                asked_or_ended.append(lock.asked.wait(timeout=WRITER_WAIT))
            if isinstance(value, dict):
                tables_set.append(name)
            lock.steps.append((name, value))
            super().__setattr__(name, value)

    try:
        constructed = FirstConstructionMeetsASecond()
        constructed.register_feature("zz_first_feature", ["zz_first_word"])
    finally:
        for second in seconds:
            second.join(timeout=2 * WRITER_WAIT)

    assert asked_or_ended == [True], "no second construction met the first"
    assert not seconds[0].is_alive(), "the second construction never returned"
    assert errors == []
    assert len(tables_set) == len(set(tables_set)), "the set-up ran twice"
    after_the_flag = lock.steps[lock.steps.index(("_initialized", True)) + 1]
    assert after_the_flag == "released", "the flag was not set last"
    assert sorted(constructed.features()) == ["zz_first_feature", "zz_second_feature"]
    assert constructed.detect_feature("panther.zz_first_word") == "zz_first_feature"
    assert constructed.detect_feature("panther.zz_second_word") == "zz_second_feature"


def test_a_registration_whose_patterns_ask_for_the_registry_returns(
    registry_and_logger,
):
    """Asking for the registry returns it on a thread that holds its lock.

    register_feature reads its patterns while it holds the lock, so a pattern
    source that asks for the registry asks on that thread.
    """
    registry, _ = registry_and_logger

    class RegistryWithAWatchedLock(type(registry)):
        """A registry not constructed yet, whose lock bounds every wait."""

        _instance = None
        _lock = WatchedLock()

    asked_for = []

    def patterns():
        asked_for.append(RegistryWithAWatchedLock())
        yield "zz_new_word"

    constructed = RegistryWithAWatchedLock()
    constructed.register_feature("zz_new_feature", patterns())

    assert len(asked_for) == 1
    assert asked_for[0] is constructed
    assert constructed.detect_feature("panther.zz_new_word") == "zz_new_feature"


# The feature a lookup of this name returns, by the primary pattern "command".
COMMAND_NAME = "panther.core.command_processor"

# (case id, the lookup of COMMAND_NAME to make on the registry it is given)
LOOKUPS = [
    (
        "on the registry at hand",
        lambda registry: registry.detect_feature(COMMAND_NAME),
    ),
    (
        "on the registry asked for again",
        lambda registry: type(registry)().detect_feature(COMMAND_NAME),
    ),
]


@pytest.mark.parametrize(
    "look_up", [case[1] for case in LOOKUPS], ids=[case[0] for case in LOOKUPS]
)
def test_a_lookup_does_not_wait_for_a_registration_in_progress(
    registry_and_logger, look_up
):
    """A lookup returns while a registration on another thread holds the lock.

    The registration below holds the lock while it reads its patterns, which
    wait until the lookup has had its chance to return. Asking for the existing
    registry first does not make the lookup wait either.
    """
    registry, _ = registry_and_logger
    registering = threading.Event()
    release = threading.Event()

    def patterns():
        # register_feature reads its patterns while it holds the registry's lock
        registering.set()
        release.wait(timeout=2 * WRITER_WAIT)
        yield "zz_new_word"

    registration = threading.Thread(
        target=registry.register_feature,
        args=("zz_new_feature", patterns()),
        daemon=True,
    )
    found = []
    lookup = threading.Thread(
        target=lambda: found.append(look_up(registry)),
        daemon=True,
    )
    registration.start()
    try:
        assert registering.wait(timeout=WRITER_WAIT)
        lookup.start()
        lookup.join(timeout=WRITER_WAIT)
        waited = lookup.is_alive()
    finally:
        release.set()
        registration.join(timeout=WRITER_WAIT)
        if lookup.ident is not None:
            lookup.join(timeout=WRITER_WAIT)

    assert not waited, "the lookup waited for the registration in progress"
    assert found == ["command_generation"]


class NameInterruptedWhileHashed(str):
    """A lower-case module name whose first hashing runs an interrupt.

    The detector hashes the name in the middle of a lookup, so the interrupt
    runs on the lookup's thread at that point, as a signal handler would.
    """

    def __new__(cls, text, interrupt):
        """Build the name.

        Args:
            text: The name, already in lower case.
            interrupt: What to run, once, the first time the name is hashed.

        Returns:
            The name.
        """
        name = super().__new__(cls, text)
        name.interrupt = interrupt
        name.interrupted = False
        return name

    def lower(self):
        """Return the name itself, which is already in lower case."""
        return self

    def __hash__(self):
        """Run the interrupt the first time, then hash as a str.

        Returns:
            The hash of the name as a plain str.
        """
        if not self.interrupted:
            self.interrupted = True
            self.interrupt()
        return str.__hash__(self)


def look_up_on_a_thread(registry, name):
    """Look the name up on a daemon thread, waiting at most WRITER_WAIT for it.

    Args:
        registry: The feature registry to ask.
        name: The name to look up.

    Returns:
        Whether the lookup returned, and the features it returned.
    """
    found = []
    lookup = threading.Thread(
        target=lambda: found.append(registry.detect_feature(name)), daemon=True
    )
    lookup.start()
    lookup.join(timeout=WRITER_WAIT)
    return not lookup.is_alive(), found


class RegistryThatSaysItIsAsked:
    """A stand-in for the registry in a module that asks it, noting the first ask.

    The statistics ask for a feature while they hold their own lock, so once
    ``asked`` is set the thread that asks holds that lock.
    """

    def __init__(self, registry):
        """Keep the registry to ask.

        Args:
            registry: The feature registry that answers.
        """
        self.registry = registry
        self.asked = threading.Event()

    def detect_feature(self, module_name):
        """Say that a feature is asked for, then ask the registry.

        Args:
            module_name: The name to look up.

        Returns:
            The feature the registry detects.
        """
        self.asked.set()
        return self.registry.detect_feature(module_name)


def test_a_lookup_interrupted_to_read_the_statistics_returns(
    registry_and_logger, monkeypatch
):
    """A lookup returns when its interrupt reads statistics another thread records.

    A thread records a log message, which holds the collector's lock while it
    asks the detector for the message's feature. Once it asks, the interrupt
    reads the statistics, which waits for the collector's lock, as the
    statistics display's stop handler does on Ctrl-C.
    """
    registry, _ = registry_and_logger
    asked_registry = RegistryThatSaysItIsAsked(registry)
    monkeypatch.setattr(log_statistics_collector, "feature_registry", asked_registry)
    collector = LogStatisticsCollector(track_performance=False)
    record = logging.LogRecord(
        "panther.zz.worker", logging.INFO, "/zz/zz_worker.py", 1, "zz", None, None
    )
    asked = []
    stats = []

    def read_the_statistics_while_a_thread_records():
        recording = threading.Thread(
            target=collector.record_log_message, args=(record,), daemon=True
        )
        recording.start()
        asked.append(asked_registry.asked.wait(timeout=WRITER_WAIT))
        stats.append(collector.get_real_time_stats())
        recording.join(timeout=WRITER_WAIT)

    name = NameInterruptedWhileHashed(
        UNMATCHED_NAME, read_the_statistics_while_a_thread_records
    )

    returned, found = look_up_on_a_thread(registry, name)

    assert returned, "the lookup and the recording thread waited for each other"
    assert found == [None]
    assert asked == [True], "the recording thread never asked for the feature"
    assert stats[0]["session_info"]["total_messages"] == 1


class StatisticsHandlerWithAWatchedLock(LogStatisticsHandler):
    """A statistics handler whose logging lock bounds every wait.

    A lookup and a logging thread that wait for each other then end, so no
    thread keeps the lock, which logging takes again at exit.
    """

    def createLock(self):
        """Give the handler the lock logging takes around each record."""
        self.lock = WatchedLock()


def test_a_lookup_interrupted_to_log_while_a_thread_logs_returns(
    registry_and_logger, monkeypatch
):
    """A guard: a lookup returns when its interrupt logs beside a logging thread.

    A thread logs a record, so the statistics handler holds its lock while it
    asks the detector for the record's feature. Once it asks, the interrupt logs
    through the same handler, which waits for the handler's lock. A lookup that
    takes the registry's lock fails it.
    """
    registry, _ = registry_and_logger
    asked_registry = RegistryThatSaysItIsAsked(registry)
    monkeypatch.setattr(log_statistics_handler, "feature_registry", asked_registry)
    monkeypatch.setattr(log_statistics_collector, "feature_registry", registry)
    collector = LogStatisticsCollector(track_performance=False)
    # Built directly, so no logging configuration reaches it
    counted_logger = logging.Logger("panther.zz.worker")
    counted_logger.addHandler(StatisticsHandlerWithAWatchedLock(collector))
    counted_logger.propagate = False
    asked = []

    def log_while_a_thread_logs():
        logging_thread = threading.Thread(
            target=counted_logger.warning, args=("zz from the thread",), daemon=True
        )
        logging_thread.start()
        asked.append(asked_registry.asked.wait(timeout=WRITER_WAIT))
        counted_logger.warning("zz interrupted")
        logging_thread.join(timeout=WRITER_WAIT)

    name = NameInterruptedWhileHashed(UNMATCHED_NAME, log_while_a_thread_logs)

    returned, found = look_up_on_a_thread(registry, name)

    assert returned, "the lookup and the logging thread waited for each other"
    assert found == [None], "the lookup or its interrupt raised"
    assert asked == [True], "the logging thread never asked for the feature"
    assert collector.get_real_time_stats()["session_info"]["total_messages"] == 2


class SameThreadDetectingFilter(logging.Filter):
    """A logger filter that asks the registry, on the logging thread, for a feature.

    It stands for the statistics handler, which asks the detector for every
    record it counts. A filter runs without a handler's lock, which a lookup
    that never returns would keep, and which logging takes again at exit.
    """

    def __init__(self, registry):
        """Keep the registry to ask.

        Args:
            registry: The feature registry the filter asks.
        """
        super().__init__()
        self.registry = registry
        self.features = []

    def filter(self, record):
        """Record the feature the registry detects for the record's logger.

        Args:
            record: The log record.

        Returns:
            True: every record goes on.
        """
        self.features.append(self.registry.detect_feature(record.name))
        return True


def test_a_lookup_interrupted_to_log_returns(registry_and_logger):
    """A guard: a lookup returns when its interrupt logs a record.

    The detector is asked on the thread of the lookup the interrupt runs in, as
    the statistics handler asks it about a record a signal handler logs. A
    lookup that takes the registry's lock fails it.
    """
    registry, _ = registry_and_logger
    detecting = SameThreadDetectingFilter(registry)
    # Built directly, so no logging configuration reaches it
    interrupt_logger = logging.Logger(COMMAND_NAME)
    interrupt_logger.addFilter(detecting)
    interrupt_logger.addHandler(logging.NullHandler())
    interrupt_logger.propagate = False
    name = NameInterruptedWhileHashed(
        UNMATCHED_NAME, lambda: interrupt_logger.warning("zz interrupted")
    )

    returned, found = look_up_on_a_thread(registry, name)

    assert returned, "the lookup the interrupt logs from waited for itself"
    assert found == [None]
    assert detecting.features == ["command_generation"]


def test_a_reset_leaves_the_detector_nothing_to_match(registry_and_logger):
    """A guard: after a reset no pattern matches, and a new registration is matched.

    A reset that does not rebuild the copy of the pattern tables fails it.
    """
    registry, _ = registry_and_logger
    assert registry.detect_feature("panther.core.command_processor") == (
        "command_generation"
    )

    registry.reset()

    assert registry.detect_feature("panther.core.command_processor") is None
    registry.register_feature("zz_new_feature", ["command"])
    assert registry.detect_feature("panther.core.command_processor") == (
        "zz_new_feature"
    )


def registry_that_pauses(registry_class, pause):
    """Return a registry not constructed yet that pauses around its own steps.

    It calls ``pause`` before and after each table is cleared, each attribute is
    set and each table is asked for a key, on the thread that takes the step.

    Args:
        registry_class: The class of the registry to construct.
        pause: What to call at each pause, without arguments.

    Returns:
        The registry, holding no feature.
    """

    class TableThatPauses(dict):
        """A table of the registry that pauses when it is cleared or asked."""

        def clear(self):
            """Clear the table, between two pauses."""
            pause()
            super().clear()
            pause()

        def get(self, key, default=None):
            """Read the value of a key, between two pauses.

            Args:
                key: The key to read.
                default: What to return for a key the table does not hold.

            Returns:
                The key's value, or the default.
            """
            pause()
            value = super().get(key, default)
            pause()
            return value

    class RegistryThatPauses(registry_class):
        """A registry not constructed yet, whose tables pause."""

        _instance = None

        def __setattr__(self, name, value):
            """Set the attribute, between two pauses.

            Args:
                name: The attribute to set.
                value: The value; a dictionary becomes a table that pauses.
            """
            if isinstance(value, dict):
                value = TableThatPauses(value)
            pause()
            super().__setattr__(name, value)
            pause()

    return RegistryThatPauses()


def register_one_name_of_each_kind(registry):
    """Register what NAMES_DURING_A_RESET looks up.

    Args:
        registry: The registry to register on.
    """
    registry.register_feature("zz_pattern_feature", ["zz_word"])
    registry.register_feature("zz_fallback_feature", ["zz_last_word"], fallback=True)
    registry.register_module("zz_word.zz_mapped", "zz_mapped_feature")


# (case id, a name, its feature before the reset); after it, no name has one. The
# mapped name also holds the primary pattern, whose feature it never has.
NAMES_DURING_A_RESET = [
    ("a mapped name", "zz_word.zz_mapped", "zz_mapped_feature"),
    ("a primary pattern", "zz_word.zz_other", "zz_pattern_feature"),
    ("a fallback pattern", "zz_last_word", "zz_fallback_feature"),
    ("neither", UNMATCHED_NAME, None),
]


@pytest.mark.parametrize(
    "name, before",
    [case[1:] for case in NAMES_DURING_A_RESET],
    ids=[case[0] for case in NAMES_DURING_A_RESET],
)
def test_a_lookup_during_a_reset_gives_the_old_or_the_new_answer(
    registry_and_logger, name, before
):
    """A lookup at any step of a reset finds the feature from before it, or none."""
    registry, _ = registry_and_logger
    resetting = []
    answers = []

    def look_up_mid_reset():
        # The lookup pauses too, on its own thread: only the reset's pauses count.
        # A lookup that waited is the last, so a registry whose lookups wait
        # fails the test after one wait
        if resetting == [threading.current_thread()] and all(
            returned for returned, _ in answers
        ):
            answers.append(look_up_on_a_thread(paused, name))

    paused = registry_that_pauses(type(registry), look_up_mid_reset)
    register_one_name_of_each_kind(paused)
    resetting.append(threading.current_thread())
    paused.reset()
    resetting.clear()

    assert all(returned for returned, _ in answers), "a lookup waited for the reset"
    features = [feature for _, found in answers for feature in found]
    assert features[0] == before, "the first lookup came after the reset had begun"
    assert features[-1] is None, "the last lookup came before the reset had ended"
    assert [found for found in features if found not in (before, None)] == []


@pytest.mark.parametrize("pause_of_the_reset", [0, 1], ids=["before", "after"])
@pytest.mark.parametrize(
    "name, before",
    [case[1:] for case in NAMES_DURING_A_RESET],
    ids=[case[0] for case in NAMES_DURING_A_RESET],
)
def test_a_reset_during_a_lookup_gives_the_old_or_the_new_answer(
    registry_and_logger, name, before, pause_of_the_reset
):
    """A guard: a whole reset beside the read of the direct mappings splits no lookup.

    The reset runs on another thread just before the lookup reads them, or just
    after. A lookup that reads the copy of the pattern tables first fails it.
    """
    registry, _ = registry_and_logger
    looking_up = []
    pauses = []
    reset_ended = []

    def reset_mid_lookup():
        if looking_up != [threading.current_thread()]:
            return
        pauses.append("pause")
        if len(pauses) == pause_of_the_reset + 1:
            reset = threading.Thread(target=paused.reset, daemon=True)
            reset.start()
            reset.join(timeout=WRITER_WAIT)
            reset_ended.append(not reset.is_alive())

    paused = registry_that_pauses(type(registry), reset_mid_lookup)
    register_one_name_of_each_kind(paused)
    looking_up.append(threading.current_thread())
    found = paused.detect_feature(name)
    looking_up.clear()

    assert reset_ended == [True], "no reset ended in the middle of the lookup"
    assert found in (before, None)
    assert paused.detect_feature(name) is None


# A module whose name holds a core pattern of another feature, "service".
DECORATED_MODULE = "panther.plugins.services.zz_plugin"


@pytest.fixture
def logger_name_of():
    """Yield a function that makes a class's own logger and returns its name.

    The loggers it makes for classes of DECORATED_MODULE are dropped afterwards.
    """
    yield lambda plugin_class: plugin_class().logger.name
    for name in list(logging.Logger.manager.loggerDict):
        if name.startswith(DECORATED_MODULE):
            drop_logger(name)


def decorated_class(registry_module, class_name, *arguments, module=DECORATED_MODULE):
    """Return a new class of a plugin's module, decorated for a feature.

    The class logs through FeatureLoggerMixin. Its ``__qualname__`` is that of a
    class nested in another, so it is not its ``__name__``, which the mixin names a
    logger by.

    Args:
        registry_module: The copy of the registry's module whose decorator to use.
        class_name: The name of the class.
        *arguments: The decorator's arguments.
        module: The name of the class's module.

    Returns:
        What the decorator returns for the class.
    """
    plugin_class = type(
        class_name,
        (FeatureLoggerMixin,),
        {"__module__": module, "__qualname__": f"ZzPlugin.{class_name}"},
    )
    return registry_module.feature_logger(*arguments)(plugin_class)


def test_a_decorated_class_gives_its_own_logger_its_feature(
    registry_module, logger_name_of
):
    """The name of the logger FeatureLoggerMixin makes for the class has its feature."""
    registry = registry_module.feature_registry

    plugin_class = decorated_class(
        registry_module, "ZzClient", "zz_new_feature", ["ZZ_Extra_Word"]
    )

    assert registry.detect_feature(logger_name_of(plugin_class)) == "zz_new_feature"
    assert registry.detect_feature(DECORATED_MODULE) == "zz_new_feature"
    assert registry.detect_feature("other.zz_extra_word") == "zz_new_feature"


def test_two_decorated_classes_of_one_module_keep_their_own_features(registry_module):
    """Each class's full name has its own feature, and the module's has the last one."""
    registry = registry_module.feature_registry

    decorated_class(registry_module, "ZzClient", "zz_client_feature")
    decorated_class(registry_module, "ZzServer", "zz_server_feature")

    assert registry.detect_feature(f"{DECORATED_MODULE}.ZzClient") == (
        "zz_client_feature"
    )
    assert registry.detect_feature(f"{DECORATED_MODULE}.ZzServer") == (
        "zz_server_feature"
    )
    assert registry.detect_feature(DECORATED_MODULE) == "zz_server_feature"


def test_a_decorated_class_replaces_a_mapping_held_under_its_name(registry_module):
    """A class takes its full name over from a submodule of that name in lower case."""
    registry = registry_module.feature_registry
    registry.register_module(f"{DECORATED_MODULE}.zzclient", "zz_submodule_feature")

    decorated_class(registry_module, "ZzClient", "zz_client_feature")

    assert registry.detect_feature(f"{DECORATED_MODULE}.ZzClient") == (
        "zz_client_feature"
    )
    assert registry.detect_feature(f"{DECORATED_MODULE}.zzclient") == (
        "zz_client_feature"
    )


def test_a_name_that_extends_a_decorated_class_s_needs_a_pattern(registry_module):
    """A child of a class's logger does not take the class's feature.

    The module's name holds no core pattern, so no other feature answers for the
    child.
    """
    registry = registry_module.feature_registry
    module = "zz_vendor.zz_package"

    decorated_class(registry_module, "ZzClient", "zz_client_feature", module=module)

    assert registry.detect_feature(f"{module}.ZzClient") == "zz_client_feature"
    assert registry.detect_feature(f"{module}.ZzClient.child") is None


def test_a_decorated_class_claims_no_other_name_its_own_is_part_of(registry_module):
    """A class with a short name leaves a name that only holds the word as it was."""
    registry = registry_module.feature_registry

    decorated_class(registry_module, "Base", "zz_new_feature")

    assert registry.detect_feature("zz.basement") is None

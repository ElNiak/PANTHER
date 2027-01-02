"""Centralized logger factory system for PANTHER with feature-aware logging.

This module implements a comprehensive logging infrastructure that provides
centralized logger creation and configuration, ensuring consistent formatting,
feature-aware log level management, and advanced log statistics collection
across the entire PANTHER testing framework.

**Key Architecture Features**:
- **Centralized Configuration**: Single point of configuration for all framework loggers
- **Feature-Aware Logging**: Dynamic log levels based on component features and
  functionality
- **Color Support**: Colored console lines on a terminal, plain ones on a pipe, a
  redirected file or a terminal without colors; the log files are always plain
- **Statistics Collection**: Real-time log analysis and performance monitoring
- **Auto-Detection**: Intelligent feature detection from logger names and patterns
- **Handler Management**: Console, file and statistics handlers per logger; a
  later change of the log file or of the statistics reaches the loggers
  already made. A console handler whose stream has been closed, or that was
  made while there was no console stream, writes to the current console
  stream once there is one, and follows it from then on. A character that its
  stream's encoding cannot hold is written as its backslash escape

**Design Patterns**:
- **Factory Pattern**: Centralized logger creation with consistent configuration
- **Singleton Pattern**: Global configuration state with thread-safe initialization
- **Strategy Pattern**: Pluggable formatters and handlers based on capabilities
- **Observer Pattern**: Statistics collection via logging handler interception

**Feature Detection**:
When ``get_logger`` creates a logger, a feature the caller passes sets the
logger's console level if ``feature_levels`` has an entry for it;
``LoggerMixin`` classes pass the one the feature registry returns for their
``<module>.<class>`` logger name. Without a passed feature, the
feature comes from the feature registry (``feature_registry`` in
``feature_registry.py``), asked with the logger's name: a direct module mapping
first, then the first registered feature with a primary pattern found in the
name, in registration order, and only then the fallback patterns, in the same
order. A ``feature_levels`` entry for that feature sets the logger's console
level. When ``get_logger`` returns a logger it already configured, only a
passed feature with an entry changes it (its console level); the registry is
not asked again. ``update_all_feature_levels``, which ``ExperimentManager``
calls once it has the experiment's feature levels, asks the registry again
with each configured logger's name and, where that feature has an entry,
resets the logger's console level to it (and its file handlers' level when
``debug_file_logging`` is off), replacing the level a passed feature set;
where the registry's feature has no entry, it uses the logger's passed feature
(below) when that has one. A library logger's file handlers are set as below
instead. Handlers the factory did not make keep their levels, and a logger that
holds none the factory made, such as a test case's, keeps its own level too. A
name that is only the missing parent of a dotted logger name gets no logger.

When ``initialize`` changes the level, every console handler that no current
``feature_levels`` entry sets moves to it: the root logger's, and that of each
logger the factory made whose feature has no entry. A logger's passed feature
is the last one passed with an entry, or else the one passed when it was
made; its feature is that one when it has an entry, or else the one the
registry gives its name. So the loggers made at
import, at ERROR, and those made after the CLI's flag, at its level, take a
run's level once ``ExperimentManager`` initializes; their file handlers follow
as ``update_all_feature_levels`` sets them. A level the CLI's ``--debug`` or
``-v`` set is kept on the consoles: a later ``initialize`` without a
``level_from_cli`` key does not change the consoles' level, and the level it
brings becomes the level of the log files instead; one with
``level_from_cli`` False (the CLI run with neither flag) sets its own level
for both and ends the mark.

A later ``initialize`` that carries ``feature_levels`` replaces the entries, all
of them when it brings none (None or an empty map); one without the key keeps
them. Each logger whose entry was so added, changed or dropped takes the level
the new entries give it, also when the run's level stays the same: a logger
with an entry the entry's, and one without the run's. So the second of two runs
in one process does not keep the first one's entries.

The log files take the run's level, the one the run's configuration asks
for, even while a CLI flag holds the consoles at another. A logger sits at
DEBUG, so with ``debug_file_logging`` on its file handlers get every DEBUG
record, except those of the root logger and of a library's loggers; with it
off, the file handlers of a logger no ``feature_levels`` entry sets take the
run's level, and those of a logger an entry sets take its console level. The
root's file handler takes the run's level, and moves with it when
``initialize`` changes it. A library logger, one whose name's first
dotted part is a loaded module outside the panther package (docker, urllib3,
requests, aiohttp and the like), has file handlers at the run's level, or at
the level a ``feature_levels`` entry gave its console when that is more verbose,
whatever ``debug_file_logging``. A TRACE
level (5, below DEBUG), from ``feature_levels`` or the global level, lowers the
logger to TRACE, and with ``debug_file_logging`` on its file handlers too, so
the console and the log file both get its TRACE lines; a later level of DEBUG
or above puts each back at the level it had before TRACE (DEBUG for the
factory's own), or at DEBUG when it was already below DEBUG then. A logger
crosses DEBUG with the more verbose of the console's and the run's level, so
a run at TRACE under ``--debug`` or ``-v`` still writes its TRACE lines to
the log file while the console keeps the flag's level. So does a logger a
``feature_levels`` entry sets, whose console keeps the entry's level, except
when its log file takes that level too (``debug_file_logging`` off, and not a
library's logger). A global
TRACE level leaves a logger whose owner raised it above DEBUG at the owner's
level, so a logger silenced on purpose stays silent.
``level_number`` turns a level name, TRACE included, into its number.

**Handlers set later**:
Each logger ``get_logger`` configures holds its own console handler, its own
file handler on the configured ``output_file`` and, while statistics are on,
the one statistics handler every logger shares. The root logger holds the
console handler and, like those loggers, the file and statistics handlers.
When ``initialize`` changes ``output_file`` or ``debug_file_logging``, when
statistics are turned on or off, and when ``release_output_file`` clears the
log file it is given (only when that is the configured one), the factory moves
the file and statistics handlers of the root logger and of every logger it
configured that is not disabled and still holds a handler the factory made: a
file handler on the current file is added where it is missing, then one on
another file is removed and closed, and the statistics handler is added or
removed. A file handler already on the current file keeps its level. When
``initialize``'s new file cannot be opened, every logger stays on the previous
file. Since a logger holds its old and its new file open together for a moment,
one logger at a time, a move needs one free file descriptor: at the descriptor
limit (EMFILE) it raises, and every logger stays on the previous file. Console
handlers keep their levels. A logger made while a folder on the way to the
configured file is missing (its own, or that of the file a link leads to) has
no file handler, and one WARNING on the root logger names the logger, the file
and the error, and says that the lines the loggers made earlier write to that
file are lost too if it was deleted. Once the file can be opened again, the
next ``get_logger`` call for that logger gives it the file, as does switching
the statistics on; the factory's next move to another log file gives it that
one. The loggers made earlier keep writing to the file they have open, deleted
or moved, until such a move or until ``close_log_files`` closes it; their next
record then opens the file by its path, a new one if it is gone. A logger whose
owner replaced the factory's handlers with its own, such as a test case's, and a
closed logger observer's are left alone, so neither the log file nor the
statistics get their records.

The factory holds one log file for the whole process, as PANTHER supports one
live experiment per process. An experiment started while another is still open
takes the log file over, and releasing it does not give the earlier
experiment's back: the root logger and the loggers the factory configured then
write to no log file.

When a file handler the factory made was closed (by ``logging.shutdown``,
``logging.config`` or ``close_log_files``, which a run calls for its own folder
after each test) and its file cannot be opened again, ``handleError`` reports
the record on stderr, as it does for a failed write, and the code that logs goes
on.

**Console stream**:
Console handlers write to stdout. While ``console_to`` runs they write to the
stream it is given, the console handlers of loggers made inside the block
included, so a CLI command can keep stdout for its machine-readable result.
A console handler whose own stream has closed moves to the current console
stream at its next record and follows it from then on, into a later temporary
replacement of ``sys.stdout`` too, while that lasts. A console handler made
while ``sys.stdout`` is None writes to stderr, or nowhere when that is None
too, and its first record once there is a console stream moves it there, to
follow it the same way. So does one made inside a ``console_to`` block that
ends while ``sys.stdout`` is None. While there is no usable console stream, a
handler that follows it and whose own stream is None or closed moves to the
current ``sys.stderr``, when that is usable. It stays on that stream while it
is open, also when ``sys.stderr`` has been replaced since, until there is a
console stream. A console handler made on a stream that stays open keeps it.

**Colors**:
With ``enable_colors`` a console handler colors its lines while the stream it
writes to is a terminal that shows them. It looks at each record, since the
handler can move to another stream. A pipe or a redirected file gets colors only
when ``FORCE_COLOR`` is set in the environment, and nothing does when
``NO_COLOR`` is. A log file never gets the formatter's colors, whatever these say.

**Threads**:
``get_logger`` configures a new logger, and the changes of the levels and of the
console stream list the loggers, under logging's own lock. So a logger another
thread makes meanwhile takes the new settings, and two threads that ask for one
new logger give it one console handler. The factory sets a console handler's
level under it too, so a change that meets the start or the end of
``quiet_console`` is kept. That holds for one block at a time: two threads must
not start a ``quiet_console``, or a ``console_to``, at the same moment. The
factory has no lock of its own: ``logging.config`` holds logging's while it asks
for loggers. While the factory holds it, it takes no other lock, only the same one
again: it writes no record, opens and closes no file, and points no handler at
another stream, which takes the handler's lock. A handler that closes takes the
two the other way round, its own first.

**Log Level Hierarchy**:
- **TRACE**: Detailed execution flow for deep debugging
- **DEBUG**: Development debugging and internal state information
- **INFO**: General operational information and progress updates
- **WARNING**: Recoverable issues and potential problems
- **ERROR**: Error conditions that don't prevent operation
- **CRITICAL**: Fatal errors requiring immediate attention

**Performance Characteristics**:
- **Logger Creation**: <1ms overhead for logger instantiation
- **Feature Detection**: O(1) lookup via cached mappings
- **Memory Usage**: Bounded handler cache with automatic cleanup
- **File I/O**: Asynchronous file writing with configurable buffering

**Integration Features**:
- **Automatic Initialization**: Self-configuring defaults for early components
- **Runtime Updates**: Dynamic log level changes without restart; a new level
  reaches the console handlers of the existing loggers that no feature entry
  sets, and a new log file or statistics handler replaces the old one on every
  existing logger
- **Plugin Support**: Feature detection for dynamically loaded plugins
- **Handler Coordination**: Separate console and file handler level management
"""

import contextlib
import logging
import os
import sys
import weakref
from typing import Any, Dict, Iterable, Iterator, List, Optional, TextIO, Union

from .feature_registry import feature_registry

# A library's loggers write to the log file at the run's level, not at DEBUG,
# even while debug_file_logging is on: their DEBUG records carry credentials and
# addresses. docker.auth logs each registry user name it finds in the Docker
# config, and urllib3 logs the URL of every request it makes (requests and docker
# send theirs through it). A library's logger is told apart by its name, which a
# library takes from its module (logging.getLogger(__name__)): the name's first
# part is then a loaded module whose file is outside this package (see
# LoggerFactory._is_library). The root logger's file handler is held to the run's
# level too, since an unconfigured third-party logger writes through it.
_PANTHER_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)


_DEFAULT_FORMAT = "%(asctime)s [%(levelname)s] - %(module)s - %(message)s"


def _stream_is_closed(stream: Any) -> bool:
    """Tell whether ``stream`` is closed, without raising.

    A stream counts as closed when its ``closed`` is True, or when reading
    ``closed`` raises ValueError, as it does on a text wrapper whose buffer
    was detached. A stream with no ``closed`` counts as open.

    Args:
        stream: The stream to look at, or None.

    Returns:
        True if writing to ``stream`` would fail because it is closed.
    """
    try:
        # "is True": a mock standing in for stdout has a truthy "closed" too
        return getattr(stream, "closed", False) is True
    except ValueError:
        return True


def _is_usable(stream: Any) -> bool:
    """Tell whether ``stream`` is there and open.

    Args:
        stream: The stream to look at, or None.

    Returns:
        True if ``stream`` is not None and not closed.
    """
    return stream is not None and not _stream_is_closed(stream)


def is_terminal_capable(stream: Any = None) -> bool:
    """Tell whether lines written to ``stream`` may hold color codes.

    ``NO_COLOR`` in the environment says no and, without it, ``FORCE_COLOR``
    says yes, each when it is not empty, whatever the stream is. Else the stream
    must be a terminal, and ``TERM`` one that shows colors. An empty ``NO_COLOR``
    alone still gives plain lines: colorlog asks only whether it is there.

    Args:
        stream: The stream; ``sys.stdout`` when None.

    Returns:
        True if color codes would show as colors, or are asked for.
    """
    if os.environ.get("NO_COLOR"):
        return False

    if os.environ.get("FORCE_COLOR"):
        return True

    # Check if we're in a terminal
    if stream is None:
        stream = sys.stdout
    try:
        if not hasattr(stream, "isatty") or not stream.isatty():
            return False
    except (OSError, ValueError):
        # A stream that is closed or detached
        return False

    # Check TERM environment variable
    term = os.environ.get("TERM", "")
    return term not in ["dumb", "unknown"]


class _RebindingConsoleHandler(logging.StreamHandler):
    """Write to the handler's own stream until it is closed, then to the console's.

    A console handler keeps the stream it was made with, such as the stdout of
    an in-process CLI run or of a test's capture. Once that stream is closed,
    the handler's next record moves it to the current console stream: the
    stream ``LoggerFactory.console_to`` was given while that block runs, or
    else ``sys.stdout``. From then on the handler follows the console stream:
    at each record, when its stream is not the current one, it moves there. So
    it leaves a redirect's buffer, or the stream of a ``console_to`` block,
    once that ends; it also follows ``sys.stdout`` into any later temporary
    replacement, such as ``contextlib.redirect_stdout`` or a test's capture,
    while that lasts. A handler made with no stream, because there was no
    console stream then (``sys.stdout`` None), starts on ``sys.stderr``, as
    ``logging.StreamHandler`` does, or on None when that is None too, and
    follows the console stream from the start: its first record once there is
    a console stream moves it there. ``LoggerFactory.console_to`` leaves a
    handler made inside its block the same way when the block ends with no
    stdout. Any other handler made with a stream that never closed is never
    moved.

    While the console stream is None, closed or detached, the handler stays
    on its stream and writes there. If that stream is closed too, or None, a
    handler that follows the console stream moves to the current
    ``sys.stderr``, when that is usable. Otherwise the record is lost and
    reported by ``handleError`` like any failed write, which prints nothing
    while ``sys.stderr`` is None or closed. A later record moves the handler
    once the console stream is usable again. Until then a handler that moved
    to a stderr stays on it while it is open, also when ``sys.stderr`` has
    been replaced since: one that moved into a temporary stderr, such as
    ``contextlib.redirect_stderr``'s, keeps writing there once that ends, and
    nothing reports those records.

    A record that races another thread closing the stream can still be lost.
    When the stream closes before the record is written, ``handleError``
    reports it. When it closes between the write and the flush that follows,
    nothing reports it, and the record is lost if the stream's buffer was
    closed before the line was written out.
    """

    # Set once the closed-stream rule has moved the handler, from the start for
    # a handler made with no stream, or by a console_to block that ends with no
    # stdout for a handler made inside it
    _follows_console = False

    # What formats a record while the handler's stream shows no colors; None when
    # the handler's formatter colors nothing
    _plain_formatter: Optional[logging.Formatter] = None

    def __init__(self, stream: Optional[TextIO] = None) -> None:
        """Make the handler on ``stream``, or on stderr following the console.

        Args:
            stream: The stream to write to, or None when there is no console
                stream; the handler then starts on ``sys.stderr``, or on None
                when that is None too, moves to the console stream once there
                is one, and until then to a usable ``sys.stderr`` when its own
                stream is None or closed, to stay on it while it is open.
        """
        super().__init__(stream)
        if stream is None:
            self._follows_console = True

    def emit(self, record: logging.LogRecord) -> None:
        """Write the record, first moving the handler when it must.

        It moves to the console stream, or to stderr while there is none.

        Args:
            record: The record to write.
        """
        if self._follows_console or _stream_is_closed(self.stream):
            target = LoggerFactory._console_stream or sys.stdout
            if (
                self._follows_console
                and not _is_usable(target)
                and not _is_usable(self.stream)
            ):
                target = sys.stderr
            if _is_usable(target) and target is not self.stream:
                self.stream = target
                self._follows_console = True
        super().emit(record)

    def setFormatter(
        self,
        fmt: Optional[logging.Formatter],
        plain: Optional[logging.Formatter] = None,
    ) -> None:
        """Set the handler's formatter, and the one for a stream without colors.

        Args:
            fmt: The formatter.
            plain: What formats a record instead of ``fmt`` when the handler's
                stream shows no colors at that moment, or None for ``fmt`` on
                every stream.
        """
        super().setFormatter(fmt)
        self._plain_formatter = plain

    def format(self, record: logging.LogRecord) -> str:
        """Return the record's text, in characters the handler's stream can hold.

        The text has colors only when the formatter gives them and the stream
        shows them (:func:`is_terminal_capable`).

        A stream in another encoding than UTF-8, such as an ASCII or Latin-1
        terminal's, refuses the whole line for one character it cannot encode.
        Each such character is written as its backslash escape instead. A
        stream that names no encoding, or whose own error handler takes the
        character, gets the text as it is.

        Args:
            record: The record to write.

        Returns:
            The text to write.
        """
        if self._plain_formatter is not None and not is_terminal_capable(self.stream):
            text = self._plain_formatter.format(record)
        else:
            # A formatter keeps a traceback's text on the record for the next
            # handler, and colorlog colors it on Python 3.13 and later: the log
            # files must not get that one
            kept = record.exc_text
            text = super().format(record)
            record.exc_text = kept
        encoding = getattr(self.stream, "encoding", None)
        if text.isascii() or not isinstance(encoding, str):
            return text
        errors = getattr(self.stream, "errors", None)
        try:
            text.encode(encoding, errors if isinstance(errors, str) else "strict")
        except UnicodeEncodeError:
            return text.encode(encoding, "backslashreplace").decode(encoding)
        except LookupError:
            # An encoding or an error handler Python does not know: the write tells
            return text
        return text

    def handleError(self, record: logging.LogRecord) -> None:
        """Print a report on ``sys.stderr`` of a record that could not be written.

        When that is closed, as when it is None, nothing is printed and
        nothing raised: the code that logs is not told that its record is
        lost. A ValueError (such as a character of the traceback that stderr
        cannot encode) or an OSError that logging lets out of the report ends
        it there without being raised. logging replaces a message or argument
        it cannot print by a note. Any other error that leaves logging's
        report is raised, such as that of a ``sys.stderr`` that becomes None
        while the report is written.

        Args:
            record: The record that could not be written.
        """
        # What writing the report to a closed stderr raises. logging itself
        # drops an OSError
        with contextlib.suppress(ValueError):
            super().handleError(record)

    def flush(self) -> None:
        """Flush the handler's stream, unless that stream is closed.

        The check and the flush run under the handler's lock, which a move of
        the handler's stream (``LoggerFactory.console_to``) takes too, so
        another thread cannot put a closed stream in between. The lock does
        not stop the stream's owner from closing the stream itself in between;
        the flush then raises nothing either.

        Raises:
            ValueError: When the flush of a stream that is still open raises it.
            OSError: When the stream cannot be flushed, such as a broken pipe.
        """
        self.acquire()
        try:
            if _stream_is_closed(self.stream):
                return
            try:
                super().flush()
            except ValueError:
                if not _stream_is_closed(self.stream):
                    raise
        finally:
            self.release()


class _LogFileHandler(logging.FileHandler):
    """Write to the log file, handing a failed reopen to ``handleError``.

    logging opens a closed file again at the next record, and raises a failure
    of that open into the code that logs. Here ``handleError`` reports it, as
    it reports a failed write. Only a record is guarded: making the handler
    still raises when the file cannot be opened.
    """

    def emit(self, record: logging.LogRecord) -> None:
        """Write the record, first opening the file again when it was closed.

        Args:
            record: The record to write.

        Raises:
            RecursionError: As from logging's own stream handlers.
        """
        try:
            super().emit(record)
        except RecursionError:
            raise
        except Exception:
            self.handleError(record)


def get_logger_from_factory(name: Optional[str] = None) -> logging.Logger:
    """Return a logger as ``logging.getLogger`` does, configured by the factory.

    It stands in for ``logging.getLogger`` once :class:`LoggerFactory` is
    initialized. A function of the module, not one made inside a method:
    pickling a logger names the function ``logging.getLogger`` holds, and pickle
    finds a function only by its name in its module.

    Args:
        name: The logger's name; None or "root" gives the root logger.

    Returns:
        The root logger as logging keeps it, or the logger
        :meth:`LoggerFactory.get_logger` configures.

    Raises:
        OSError: When a new logger's log file cannot be opened for another
            reason than a missing folder.
    """
    # For the root logger or None, use original
    if name is None or name == "root":
        return logging._original_getLogger(name)

    # For named loggers, always use our factory to ensure consistent formatting
    # This ensures ALL loggers get colored output if colors are enabled
    return LoggerFactory.get_logger(name)


class LoggerFactory:
    """Centralized logger factory with feature-aware level management.

    Provides consistent logger creation with automatic feature detection,
    dynamic log level management, color terminal support, and optional
    statistics collection. Singleton pattern ensures unified configuration.

    Features:
        - Feature-aware logging with automatic level assignment by component
        - Dynamic runtime configuration updates
        - Multi-handler support (console + file with independent levels)
        - Optional statistics collection

    Example:
        >>> logger = LoggerFactory.get_logger(__name__)
        >>> LoggerFactory.update_all_feature_levels({"event_system": "DEBUG"})
    """

    _initialized = False
    _root_logger_configured = False
    _config: Dict[str, Any] = {}
    _handler_cache: Dict[str, logging.Handler] = {}
    _feature_levels: Dict[str, Any] = {}
    # While quiet_console runs: the console floor, and each raised handler's own level
    _quiet_console_level: Optional[int] = None
    _quiet_console_saved: Dict[logging.Handler, int] = {}
    # While console_to runs: the stream console handlers write to
    _console_stream: Optional[TextIO] = None
    # While console_to runs: the console handlers made since it started. Weak
    # references, so a handler dropped inside the block is freed
    _made_in_console_to: List["weakref.ref[logging.Handler]"] = []

    @classmethod
    def _ensure_early_initialization(cls):
        """Initialize LoggerFactory with sensible defaults if not already done."""
        if not cls._initialized:
            cls.initialize(
                {
                    "level": "ERROR",  # Default to ERROR level for early loggers
                    "format": _DEFAULT_FORMAT,
                    "enable_colors": True,
                }
            )

    @classmethod
    def initialize(cls, config: Dict[str, Any]) -> None:
        """Initialize the logger factory with configuration.

        Args:
            config: Logging configuration dictionary containing:
                - level: Logging level (DEBUG, INFO, etc.)
                - format: Log message format string
                - enable_colors: Whether the console's lines are colored on a
                  terminal; the log files never are
                - output_file: Optional log file path; a relative one is taken
                  from the working directory of this call, and stays there
                  when a later call gives the same path again, until the
                  file is released or another path is given
                - debug_file_logging: Whether file handlers take DEBUG records
                  whatever the console level (default True)
                - feature_levels: Optional feature-specific logging levels; a
                  later call without the key keeps those it has
                - level_from_cli: True when the CLI's ``--debug`` or ``-v``
                  flag sets ``level``, False when the CLI ran with neither

        Once initialized, a later call merges ``config`` only when it carries
        ``enable_colors``. When the stored configuration has a true
        ``level_from_cli`` and ``config`` has no ``level_from_cli`` key, the
        stored ``level`` is kept for the consoles and ``config``'s ``level``
        becomes the level of the log files; a ``level`` that names no level,
        or names NOTSET, is dropped and changes neither. Any other
        ``config`` that brings a ``level`` or a ``level_from_cli`` sets the
        log files back to the consoles' level, and a ``level`` it brings is
        set for both; one whose ``level_from_cli`` is False also clears the
        mark. When the
        merge changes the consoles' or the log files' level, the console
        handlers of the loggers already made that no ``feature_levels`` entry
        sets move to the consoles' level, the root logger's included, and
        their file handlers and the root's are set from the log files' level
        (see "Feature Detection" in the module's documentation). A logger an
        entry sets, and its file handlers, move only when the log files' level
        turns to TRACE or leaves it. A ``feature_levels`` key replaces the
        stored entries, also without ``enable_colors`` and when it holds None or
        an empty map; each logger whose entry it adds, changes or drops then
        takes its new level, whether the run's level changed or not. When the
        merge changes ``output_file``, the file
        handlers of the loggers already made move to the new file, as on the
        first call. A change of ``debug_file_logging`` alone moves nothing and
        leaves the levels of the file handlers already made: it sets the level
        only of file handlers made from then on. When the merge's move raises,
        for example because a file handler on the new ``output_file`` cannot be
        opened (any exception, KeyboardInterrupt included), the configuration
        goes back to what it was before the call and every logger goes back to
        the previous file before the error is raised again, so the same call
        made again later moves them all; no console handler moves to the new
        ``level`` then. The first call puts nothing back.

        Raises:
            OSError: When ``output_file`` cannot be opened. Only a later call
                restores the previous configuration first.
        """
        if cls._initialized:
            level = cls._configured_level()
            file_level = cls._configured_file_level()
            # If already initialized, update config if new one has more settings
            if config.get("enable_colors") is not None:
                if cls._config.get("level_from_cli") and "level_from_cli" not in config:
                    # The level the CLI's --debug or -v set outlasts the level
                    # a later configuration brings on the consoles; a call that
                    # says level_from_cli False brings its own level and ends
                    # that. The configuration's level still sets the log
                    # files, when it names a level above NOTSET
                    run_level = config.get("level")
                    config = {
                        key: value for key, value in config.items() if key != "level"
                    }
                    if (
                        isinstance(run_level, str)
                        and level_number(run_level, default=-1) > logging.NOTSET
                    ):
                        config["file_level"] = run_level
                elif "level" in config or "level_from_cli" in config:
                    # The log files follow the consoles' level again
                    config = {**config, "file_level": None}
                config = cls._with_absolute_output_file(config, cls._config)
                previous_config = dict(cls._config)
                file_settings = cls._file_settings()
                cls._config.update(config)
                if cls._file_settings() != file_settings:
                    try:
                        cls._reapply_handlers()
                    except BaseException:
                        # Put every logger back on the previous file, so no
                        # logger is left half-moved and a retry is not a no-op
                        cls._config.clear()
                        cls._config.update(previous_config)
                        cls._reapply_handlers()
                        raise
            previous_entries = cls._feature_levels
            if "feature_levels" in config:
                cls._feature_levels = cls._extract_feature_levels(
                    config["feature_levels"]
                )
            level_changed = (
                cls._configured_level() != level
                or cls._configured_file_level() != file_level
            )
            if level_changed or cls._feature_levels != previous_entries:
                cls._relevel_console(
                    level_changed,
                    previous_entries,
                    from_trace=file_level is not None
                    and logging.NOTSET < file_level < logging.DEBUG,
                )
            return

        cls._config = cls._with_absolute_output_file(config)
        cls._feature_levels = cls._extract_feature_levels(config.get("feature_levels"))
        cls._setup_root_logger()
        cls._reapply_handlers()
        cls._patch_logging_getlogger()
        cls._initialized = True

    @staticmethod
    def _with_absolute_output_file(
        config: Dict[str, Any], current: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Return ``config`` with its ``output_file`` made absolute.

        The path is read again for each logger made later. A relative one
        would then follow the working directory, and raise once that is gone.

        Args:
            config: The configuration ``initialize`` was given.
            current: The configuration it is merged into, if any. The path
                that gave that one's file, given again, still names that file.

        Returns:
            ``config`` itself when it names no ``output_file``, or is a copy
            of a configuration returned before that still names its file.
            Else a copy that also holds, in ``output_file_given``, the path as
            given and the absolute one made from it, together: a copy whose
            ``output_file`` was changed is so told from an unchanged one.

        Raises:
            FileNotFoundError: When a relative path is made absolute and the
                working directory is gone.
        """
        given = config.get("output_file")
        if not given:
            return config
        if config.get("output_file_given", (None, None))[1] == given:
            return config
        stored = current or {}
        pair = (given, stored.get("output_file"))
        if stored.get("output_file_given") != pair:
            pair = (given, os.path.abspath(os.fspath(given)))
        return {**config, "output_file": pair[1], "output_file_given": pair}

    @classmethod
    def _file_settings(cls) -> tuple:
        """Return the configured ``output_file`` and ``debug_file_logging``."""
        return (
            cls._config.get("output_file"),
            cls._config.get("debug_file_logging", True),
        )

    @classmethod
    def _extract_feature_levels(cls, feature_config) -> Dict[str, str]:
        """Extract feature levels from configuration object."""
        if not feature_config:
            return {}

        feature_levels = {}

        # Debug logging to track feature levels extraction
        logging.debug(f"_extract_feature_levels called with: {type(feature_config)}")
        if hasattr(feature_config, "__dict__"):
            logging.debug(
                "feature_config attributes: "
                f"{list(feature_config.__dict__.keys())[:5]}..."
            )
        elif isinstance(feature_config, dict):
            logging.debug(f"feature_config keys: {list(feature_config.keys())[:5]}...")

        # Handle different config formats (dict or dataclass)
        if hasattr(feature_config, "__dict__"):
            # Dataclass - extract attributes
            for attr_name in dir(feature_config):
                if not attr_name.startswith("_") and hasattr(feature_config, attr_name):
                    value = getattr(feature_config, attr_name)
                    if hasattr(value, "name"):  # Enum value
                        feature_levels[attr_name] = value.name
                    elif isinstance(value, str):
                        feature_levels[attr_name] = value
        elif isinstance(feature_config, dict):
            # Dictionary format
            for key, value in feature_config.items():
                if hasattr(value, "name"):  # Enum value
                    feature_levels[key] = value.name
                elif isinstance(value, str):
                    feature_levels[key] = value

        return feature_levels

    @classmethod
    def _setup_root_logger(cls) -> None:
        """Set the root logger's level and give it the factory's console handler.

        Its file and statistics handlers come from ``_reapply_handlers``.
        """
        if cls._root_logger_configured:
            return

        root_logger = logging.getLogger()

        # Clear any existing handlers
        root_logger.handlers.clear()

        # Console handler: use configured level
        console_level = level_number(cls._config.get("level", "INFO"))

        # Set root logger to DEBUG level, or to TRACE for a TRACE console, to
        # capture all messages. Individual handlers will filter based on their
        # own levels
        root_logger.setLevel(min(logging.DEBUG, console_level))

        formatter = cls._create_formatter()

        console_handler = cls._get_or_create_handler(
            "console", cls._make_console_handler()
        )
        cls._set_console_level(console_handler, console_level)
        console_handler.setFormatter(formatter, plain=cls._create_file_formatter())
        console_handler._panther_factory = True
        root_logger.addHandler(console_handler)

        cls._root_logger_configured = True

    @classmethod
    def _make_console_handler(cls) -> _RebindingConsoleHandler:
        """Make a console handler on the console stream of the moment.

        One made while ``console_to`` runs is noted, for the end of the block
        to give it a stream of its own.
        """
        stream = cls._console_stream
        handler = _RebindingConsoleHandler(stream or sys.stdout)
        if stream is not None:
            cls._made_in_console_to.append(weakref.ref(handler))
        return handler

    @classmethod
    def _create_formatter(cls) -> logging.Formatter:
        """Create a console handler's formatter based on configuration.

        It colors its lines when ``enable_colors`` is on, whatever they are
        written to: the handler takes :meth:`_create_file_formatter`'s for a
        stream that shows no colors.
        """
        format_string = cls._config.get("format", _DEFAULT_FORMAT)

        if cls._config.get("enable_colors", False):
            with contextlib.suppress(ImportError):
                import colorlog

                # Use colorlog exactly like the original ExperimentManager did
                color_format = format_string.replace(
                    "%(levelname)s", "%(log_color)s%(levelname)s"
                )
                return colorlog.ColoredFormatter(
                    color_format,
                    datefmt="%Y-%m-%d %H:%M:%S",
                    log_colors={
                        "TRACE": "blue",
                        "DEBUG": "cyan",
                        "INFO": "green",
                        "WARNING": "yellow",
                        "ERROR": "red",
                        "CRITICAL": "red,bg_white",
                    },
                    reset=True,
                    # style='%'
                )
        return cls._create_file_formatter()

    @classmethod
    def _create_file_formatter(cls) -> logging.Formatter:
        """Create a formatter for a log file: the configured format, no colors."""
        return logging.Formatter(
            cls._config.get("format", _DEFAULT_FORMAT), datefmt="%Y-%m-%d %H:%M:%S"
        )

    @classmethod
    def _patch_logging_getlogger(cls) -> None:
        """Patch logging.getLogger to use LoggerFactory for consistent formatting."""
        # Store the original getLogger function
        if not hasattr(logging, "_original_getLogger"):
            logging._original_getLogger = logging.getLogger

        # Replace the logging.getLogger function
        logging.getLogger = get_logger_from_factory

    @classmethod
    def _get_or_create_handler(
        cls, name: str, handler: logging.Handler
    ) -> logging.Handler:
        """Get or create a handler, avoiding duplicates."""
        if name not in cls._handler_cache:
            cls._handler_cache[name] = handler
        return cls._handler_cache[name]

    @classmethod
    def get_logger(cls, name: str, feature: Optional[str] = None) -> logging.Logger:
        """Get a logger with consistent configuration and feature-aware logging level.

        A new logger gets no file handler when a folder on the way to the
        configured ``output_file`` is missing: a WARNING on the root logger
        names the logger, the file and the error, and the logger is returned
        with its other handlers. Any other failure to open the file for a new
        logger is raised. Each later call for a logger made without its file
        tries the file again, without a new WARNING, and returns the logger
        without it when it still cannot be opened, whatever the reason. A
        logger that is disabled, or whose owner replaced the factory's
        handlers, is left as it is.

        Args:
            name: Logger name (usually module or class name)
            feature: Optional feature name for feature-specific logging levels

        Returns:
            Configured logger instance

        Raises:
            OSError: When a new logger's log file cannot be opened for another
                reason than a missing folder.
        """
        # Ensure factory is initialized with default config if needed
        cls._ensure_early_initialization()

        # Use original getLogger to avoid recursion
        if hasattr(logging, "_original_getLogger"):
            logger = logging._original_getLogger(name)
        else:
            logger = logging.getLogger(name)

        if not hasattr(logger, "_panther_configured"):
            # Create formatter like original code
            formatter = cls._create_formatter()
            # A change of the levels or of the console stream finds this logger
            # whole, or not made yet: it changes the settings first and then
            # lists the loggers under this lock (_made_loggers), so a logger
            # that lists misses reads the new settings. It is logging's own lock,
            # not one of the factory's: logging.config holds it while it asks for
            # loggers, so two threads could each hold one lock and wait for the
            # other. For the same reason nothing in here logs, opens or closes a
            # file, or takes a handler's lock: a handler that is closed takes
            # this lock while it holds its own
            with logging._lock:  # type: ignore[attr-defined]
                is_new = not hasattr(logger, "_panther_configured")
                if is_new:
                    cls._configure_new_logger(logger, feature, formatter)
            if is_new:
                cls._log_level_choice(name, feature)
                feature = None

        # Update console handler level if feature-specific level is available
        if feature and feature in cls._feature_levels:
            with logging._lock:  # type: ignore[attr-defined]
                cls._relevel_requested_logger(logger, feature)

        if hasattr(logger, "_panther_in_making"):
            # Add the file handler if output_file is configured, and the statistics
            # handler while statistics are on. Code that only asks for a logger
            # must not fail because the log file's folder was removed. A second
            # thread that asks for the logger meanwhile does this too, so that no
            # caller gets a logger without its log file
            try:
                cls._sync_file_and_statistics_handlers(logger, skip_missing_folder=True)
            except BaseException:
                # The next call makes the logger again and raises this again
                if vars(logger).pop("_panther_in_making", False):
                    vars(logger).pop("_panther_configured", None)
                raise
            logger._panther_configured = True
            vars(logger).pop("_panther_in_making", None)
        elif hasattr(logger, "_panther_skipped_file") and cls._keeps_handlers_of(
            logger
        ):
            # Made while the log file's folder was missing: try the file
            # again. When it still cannot be opened, for whatever reason, the
            # logger is returned as it is, for a later call to try again
            with contextlib.suppress(OSError):
                cls._sync_file_and_statistics_handlers(logger)
        return logger

    @classmethod
    def _configure_new_logger(
        cls, logger: logging.Logger, feature: Optional[str], formatter: Any
    ) -> None:
        """Give a new logger its level and its console handler, and mark it.

        The caller holds logging's lock and gives the logger its file and
        statistics handlers once it has let the lock go.

        Args:
            logger: A logger the factory has not configured.
            feature: The feature the caller of ``get_logger`` passed, or None.
            formatter: The console handler's formatter.

        Raises:
            ValueError: If the level it takes is not a level name.
        """
        # Determine console logging level (feature-specific or default)
        console_level = cls._get_effective_level(logger.name, feature)

        # Set logger to DEBUG, or to a TRACE console level, to capture all
        # messages for file handler. It also takes the run's TRACE when its log
        # file does: under a CLI flag, or beside a feature entry's console level
        if cls._feature_console_level(logger.name, feature) is None:
            run_level = cls._configured_file_level()
        else:
            run_level = cls._entry_gate_level(logger, console_level)
        logger_level = min(
            logging.DEBUG,
            console_level,
            run_level if run_level is not None else console_level,
        )
        if logging.NOTSET < logger_level < logging.DEBUG:
            # The level it goes back to once neither the run nor an entry is at
            # TRACE; without it, a later run takes this TRACE for its owner's
            logger._panther_level_before_trace = logging.DEBUG
        logger.setLevel(logger_level)
        # A later level change reads the passed feature's entry again
        logger._panther_feature = feature

        # Clear existing handlers to avoid duplicates and set propagate to False
        logger.handlers.clear()
        logger.propagate = False

        # Add console handler with configured level
        console_handler = cls._make_console_handler()
        cls._set_console_level(console_handler, console_level)
        console_handler.setFormatter(formatter, plain=cls._create_file_formatter())
        console_handler._panther_factory = True
        logger.addHandler(console_handler)

        # Mark this logger as configured by us, its log file still to come
        logger._panther_in_making = True
        logger._panther_configured = True

    @classmethod
    def _relevel_requested_logger(cls, logger: logging.Logger, feature: str) -> None:
        """Give a configured logger the level of a feature it is asked for with.

        Args:
            logger: A logger the factory configured.
            feature: The feature the caller passed. One that has no
                ``feature_levels`` entry any more changes nothing.

        Raises:
            ValueError: If the entry is not a level name.
        """
        if feature not in cls._feature_levels:
            return
        logger._panther_feature = feature
        feature_level = level_number(cls._feature_levels[feature])
        gate_level = cls._gate_entry_logger(logger, feature_level)
        # Update the console handlers; the factory's file handlers keep
        # their level, but take a TRACE feature level, or the run's
        # TRACE, if debug_file_logging is on. A library logger's go along with
        # the console (_library_file_level). An owner's stay as they are
        for handler in logger.handlers:
            if cls._is_console_handler(handler):
                cls._set_console_level(handler, feature_level)
        if cls._is_library(logger):
            for handler in cls._factory_file_handlers(logger):
                handler.setLevel(cls._library_file_level(logger, feature_level))
        elif cls._config.get("debug_file_logging", True):
            for handler in cls._factory_file_handlers(logger):
                cls._gate_across_debug(handler, gate_level)

    @classmethod
    def _get_effective_level(
        cls, logger_name: str, feature: Optional[str] = None
    ) -> int:
        """Get the effective logging level for a logger, considering feature mappings.

        It logs nothing, as ``get_logger`` calls it under logging's lock.
        """
        # If explicit feature is provided and configured, use it
        if feature and feature in cls._feature_levels:
            return level_number(cls._feature_levels[feature])
        # Try to auto-detect feature from logger name
        detected_feature = cls._detect_feature_from_name(logger_name)
        if detected_feature and detected_feature in cls._feature_levels:
            return level_number(cls._feature_levels[detected_feature])

        # Fall back to default level
        return level_number(cls._config.get("level", "INFO"))

    @classmethod
    def _log_level_choice(cls, logger_name: str, feature: Optional[str] = None) -> None:
        """Log at DEBUG how a new logger's level was chosen, for a few names.

        Args:
            logger_name: The new logger's name.
            feature: The feature the caller of ``get_logger`` passed, or None.
        """
        # Debug for problematic loggers (use actual logger names from log output)
        problematic_loggers = [
            "event_manager",
            "plugin_catalog",
            "plugin_discovery",
            "docker_cache_mixin",
            "docker_builder",
            "docker_registry",
            "EventManager",
        ]
        if logger_name not in problematic_loggers:
            return
        logging.debug(f"_get_effective_level for {logger_name}, feature={feature}")
        logging.debug(f"Available feature_levels: {len(cls._feature_levels)} features")
        if feature and feature in cls._feature_levels:
            return
        detected_feature = cls._detect_feature_from_name(logger_name)
        if detected_feature and detected_feature in cls._feature_levels:
            level_name = cls._feature_levels[detected_feature].upper()
            logging.debug(f"{logger_name} -> {detected_feature} -> {level_name}")
        else:
            logging.debug(
                f"{logger_name} -> {detected_feature} (not in feature_levels)"
            )
            logging.debug(
                f"Available features: {list(cls._feature_levels.keys())[:5]}..."
            )

    @classmethod
    def _detect_feature_from_name(cls, logger_name: str) -> Optional[str]:
        """Auto-detect feature from logger name using dynamic feature registry."""
        return feature_registry.detect_feature(logger_name)

    @classmethod
    def get_feature_logger(cls, name: str, feature: str) -> logging.Logger:
        """Get a logger explicitly configured for a specific feature.

        Args:
            name: Logger name
            feature: Feature name for feature-specific logging level

        Returns:
            Configured logger instance with feature-specific level
        """
        return cls.get_logger(name, feature)

    @classmethod
    def update_all_feature_levels(cls, feature_levels_dict: Dict[str, str]) -> None:
        """Update all feature levels at once and apply to existing loggers.

        This is useful when feature levels are loaded after some loggers have
        already been created.
        Each configured logger takes the entry of the feature the registry
        gives its name, or else that of the logger's passed feature (the last
        one passed with an entry, or else the one passed when it was made).
        Handlers the factory did not make keep their levels, and a logger that
        holds none the factory made, because its owner replaced them as a test
        case does, is left as it is. A logger made before the factory replaced
        ``logging.getLogger`` is configured here; a placeholder, the entry
        logging keeps for a missing parent of a dotted name, is not made a
        logger.

        Args:
            feature_levels_dict: Dictionary mapping feature names to logging levels
        """
        if not cls._initialized:
            return

        logging.debug(
            f"update_all_feature_levels called with {len(feature_levels_dict)} features"
        )
        logging.debug(
            f"Existing loggers count: {len(logging.Logger.manager.loggerDict)}"
        )
        logging.debug(
            f"Sample features being set: {list(list(feature_levels_dict.items())[:3])}"
        )
        logging.debug(
            "Current feature_levels before update: "
            f"{list(cls._feature_levels.items())[:3] or 'empty'}"
        )

        # Update the internal feature levels dictionary
        cls._feature_levels.update(
            {k: v.upper() for k, v in feature_levels_dict.items()}
        )

        # Update all existing loggers that have been configured by us
        updated_count = 0
        skipped_count = 0
        problematic_loggers = [
            "event_manager",
            "plugin_catalog",
            "plugin_discovery",
            "docker_cache_mixin",
            "docker_builder",
            "docker_registry",
            "EventManager",
        ]

        # Walk a copy of the logger table taken under the logging lock: another
        # thread may make a logger while the levels change. The lock is held
        # only for the copy, not while the loggers are re-levelled. The copy
        # leaves out the placeholders: getLogger would make each a logger
        for logger_name in [logger.name for logger in cls._made_loggers()]:
            logger = logging.getLogger(logger_name)
            if hasattr(logger, "_panther_configured"):
                factory_handlers = [
                    handler
                    for handler in logger.handlers
                    if getattr(handler, "_panther_factory", False)
                ]
                if not factory_handlers:
                    # Its owner, such as a test case, replaced them with its own
                    skipped_count += 1
                    continue
                detected_feature = cls._detect_feature_from_name(logger_name)
                if not (detected_feature and detected_feature in cls._feature_levels):
                    # The registry gives the name no feature with an entry: the
                    # logger's passed feature (the last one passed with an
                    # entry, or else the one passed when it was made) may have one
                    detected_feature = getattr(logger, "_panther_feature", None)
                if detected_feature and detected_feature in cls._feature_levels:
                    level_name = cls._feature_levels[detected_feature]
                    new_level = level_number(level_name, default=logging.INFO)
                    gate_level = cls._gate_entry_logger(logger, new_level)

                    # Update the console handlers; file handlers follow them
                    # only if debug_file_logging is off. A library logger's file
                    # handlers take the run's level, or this feature level when
                    # it is more verbose (_library_file_level)
                    for handler in factory_handlers:
                        if isinstance(
                            handler, logging.StreamHandler
                        ) and not isinstance(handler, logging.FileHandler):
                            cls._set_console_level(handler, new_level)
                        # File handlers keep their level if debug_file_logging is
                        # enabled, but take a TRACE feature level or the run's
                        elif isinstance(handler, logging.FileHandler):
                            debug_file_logging = cls._config.get(
                                "debug_file_logging", True
                            )
                            if cls._is_library(logger):
                                handler.setLevel(
                                    cls._library_file_level(logger, new_level)
                                )
                            elif not debug_file_logging:
                                handler.setLevel(new_level)
                            else:
                                cls._gate_across_debug(handler, gate_level)
                    updated_count += 1

                    if logger_name in problematic_loggers:
                        logging.debug(
                            f"Updated {logger_name} -> {detected_feature} "
                            f"-> {level_name}"
                        )
                else:
                    skipped_count += 1
            else:
                skipped_count += 1
                if logger_name in problematic_loggers:
                    logging.debug(f"Skipped {logger_name} (no _panther_configured)")

        logging.debug(f"Updated {updated_count} loggers, skipped {skipped_count}")

    @classmethod
    @contextlib.contextmanager
    def quiet_console(cls, level: int = logging.WARNING) -> Iterator[None]:
        """Keep console lines below ``level`` off the console while the block runs.

        Raises PANTHER's console handlers to at least ``level``: the root logger's
        console handler, the stream handlers of every logger this factory
        configured, and the console handlers :meth:`get_logger` creates or
        re-levels inside the block. File handlers keep their levels, so the log
        files still get every record. Each handler gets its own level back when
        the block exits, also when it exits by an exception. A nested call
        changes nothing.

        Args:
            level: The lowest level the console shows inside the block.

        Yields:
            None.
        """
        if cls._quiet_console_level is not None:
            yield
            return

        try:
            # Under the lock _set_console_level takes: a level another thread
            # sets is noted here, or comes after this and is noted there
            with logging._lock:  # type: ignore[attr-defined]
                cls._quiet_console_saved = {}
                cls._quiet_console_level = level
                for handler in cls._console_handlers():
                    if handler not in cls._quiet_console_saved:
                        cls._set_console_level(handler, handler.level)
            yield
        finally:
            # Under the lock get_logger makes a console handler in: one made in
            # another thread is raised and noted before this, or neither. The
            # levels go back under it too, before any that another thread sets
            with logging._lock:  # type: ignore[attr-defined]
                saved = cls._quiet_console_saved
                cls._quiet_console_level = None
                cls._quiet_console_saved = {}
                for handler, original_level in saved.items():
                    handler.setLevel(original_level)

    @classmethod
    @contextlib.contextmanager
    def console_to(cls, stream: TextIO) -> Iterator[None]:
        """Send PANTHER's console lines to ``stream`` while the block runs.

        Points PANTHER's console handlers at ``stream``: the root logger's
        console handler, the stream handlers of every logger this factory
        configured, and the console handlers :meth:`get_logger` creates inside
        the block. A handler whose old stream is already closed, such as the
        stream of an earlier in-process CLI invocation, is moved without
        flushing that stream, and a stream that closes just as it is flushed
        raises nothing. File handlers are left alone. When the block exits,
        also by an exception, each moved handler gets its own stream back, and
        the console handlers made inside the block, those no longer on a
        logger included, write to the ``sys.stdout`` of that moment. When that
        is None they write to ``sys.stderr``, or nowhere while that is None
        too, until there is a console stream again, and follow it from
        then on, as a console handler made with no stdout does. A nested call
        changes nothing.

        Args:
            stream: The stream console lines go to inside the block, such as
                ``sys.stderr``.

        Yields:
            None.

        Raises:
            OSError: When an open stream that a handler leaves cannot be
                flushed, such as a broken pipe (any other error of that flush
                is raised too). Each handler has its own stream back by then.
                Raised at the start, it keeps the block from running.
        """
        if cls._console_stream is not None:
            yield
            return

        saved: Dict[logging.Handler, Any] = {}
        try:
            # Under the lock get_logger makes a console handler in: one made in
            # another thread is listed here with its own stream, or is made on
            # this one and noted. They move once the lock is free, since that
            # takes each handler's lock
            with logging._lock:  # type: ignore[attr-defined]
                cls._made_in_console_to = []
                cls._console_stream = stream
                handlers = cls._console_handlers()
            for handler in handlers:
                if handler not in saved:
                    saved[handler] = cls._point_handler_at(handler, stream)
            cls._flush_streams(saved.values())
            yield
        finally:
            # Under the lock get_logger makes a console handler in: one made in
            # another thread is noted before this, or made on stdout after it
            with logging._lock:  # type: ignore[attr-defined]
                cls._console_stream = None
                made = [reference() for reference in cls._made_in_console_to]
                cls._made_in_console_to = []
            left = [
                cls._point_handler_at(handler, old_stream)
                for handler, old_stream in saved.items()
            ]
            for handler in [*cls._console_handlers(), *filter(None, made)]:
                if (
                    handler not in saved
                    and getattr(handler, "_panther_factory", False)
                    and handler.stream is stream
                ):
                    console = sys.stdout
                    if console is None:
                        # As _RebindingConsoleHandler does when made with no stream
                        handler._follows_console = True
                        console = sys.stderr
                    left.append(cls._point_handler_at(handler, console))
            cls._flush_streams(left)

    @staticmethod
    def _point_handler_at(handler: logging.StreamHandler, stream: Any) -> Any:
        """Point a stream handler at ``stream`` and return the stream it had.

        Unlike ``StreamHandler.setStream``, it does not flush the old stream,
        so it raises nothing: the caller flushes the streams it gets back with
        :meth:`_flush_streams` once every handler has moved.
        """
        handler.acquire()
        try:
            old_stream = handler.stream
            handler.stream = stream
        finally:
            handler.release()
        return old_stream

    @staticmethod
    def _flush_streams(streams: Iterable[Any]) -> None:
        """Flush each stream once, except those that are None or closed.

        A stream its owner closes between the check and the flush raises
        nothing either. An open stream's error is raised, and leaves the
        streams after it unflushed.
        """
        for stream in {id(stream): stream for stream in streams}.values():
            if not _is_usable(stream) or not hasattr(stream, "flush"):
                continue
            try:
                stream.flush()
            except ValueError:
                if not _stream_is_closed(stream):
                    raise

    @classmethod
    def _is_console_handler(cls, handler: logging.Handler) -> bool:
        """Tell whether a handler writes to a stream rather than to a file."""
        return isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, logging.FileHandler
        )

    @classmethod
    def shows_on_console(cls, logger: logging.Logger, level: int) -> bool:
        """Tell whether a record a logger makes now would show on its own console.

        Args:
            logger: The logger that would make the record.
            level: The record's level.

        Returns:
            True if the logger takes the level and has a console handler that
            shows it. The consoles of its parents are not asked.
        """
        return logger.isEnabledFor(level) and any(
            cls._is_console_handler(handler) and handler.level <= level
            for handler in logger.handlers
        )

    @classmethod
    def _set_console_level(cls, handler: logging.Handler, level: int) -> None:
        """Set a console handler's level, held at the floor while quiet_console runs.

        Under logging's lock, as the block starts and ends under it. Setting a
        handler's level takes no lock.

        Args:
            handler: The console handler.
            level: The level it takes, at the end of the block when one runs.
        """
        with logging._lock:  # type: ignore[attr-defined]
            if cls._quiet_console_level is None:
                handler.setLevel(level)
                return
            cls._quiet_console_saved[handler] = level
            handler.setLevel(max(level, cls._quiet_console_level))

    @classmethod
    def _configured_level(cls) -> Optional[int]:
        """Return the number of the configured ``level``, or None if it names none."""
        try:
            return level_number(cls._config.get("level", "INFO"))
        except (AttributeError, ValueError):
            return None

    @classmethod
    def _file_level(cls) -> int:
        """Return the number of the level the log files take.

        It is the run's level, the one the run's configuration asks for. It
        differs from ``level`` only while a level the CLI's flag set holds the
        consoles: the stored ``file_level`` counts only while the
        ``level_from_cli`` mark holds.

        Returns:
            The level's number.

        Raises:
            ValueError: If the level is not a level name.
            AttributeError: If the level has no ``upper()``.
        """
        file_level = (
            cls._config.get("file_level") if cls._config.get("level_from_cli") else None
        )
        return level_number(file_level or cls._config.get("level", "INFO"))

    @classmethod
    def _configured_file_level(cls) -> Optional[int]:
        """Return :meth:`_file_level`, or None if the level names none."""
        try:
            return cls._file_level()
        except (AttributeError, ValueError):
            return None

    @classmethod
    def _feature_console_level(
        cls,
        name: str,
        feature: Optional[str] = None,
        feature_levels: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """Return the console level a ``feature_levels`` entry sets for a logger.

        Args:
            name: The logger's name.
            feature: The feature passed when the logger was made, or None.
            feature_levels: The entries to look in; the current ones when None.

        Returns:
            The level of the passed feature's entry, or else of the entry for
            the feature the registry gives ``name``, or None when neither has
            one.
        """
        if feature_levels is None:
            feature_levels = cls._feature_levels
        if not (feature and feature in feature_levels):
            feature = cls._detect_feature_from_name(name)
        if feature and feature in feature_levels:
            return level_number(feature_levels[feature], default=logging.INFO)
        return None

    @classmethod
    def _entry_gate_level(cls, logger: logging.Logger, entry_level: int) -> int:
        """Return the level a ``feature_levels`` entry's logger crosses DEBUG with.

        It is the entry's level, or the run's (:meth:`_file_level`) when that
        is more verbose and the logger's log file takes the run's TRACE: a
        library logger's does, and any other's while ``debug_file_logging`` is
        on. A run's level that names no level, or NOTSET, counts for nothing.

        Args:
            logger: The logger the entry sets.
            entry_level: The number of the entry's level.

        Returns:
            The level's number.
        """
        run_level = cls._configured_file_level()
        if not run_level or not (
            cls._config.get("debug_file_logging", True) or cls._is_library(logger)
        ):
            return entry_level
        return min(entry_level, run_level)

    @classmethod
    def _gate_entry_logger(cls, logger: logging.Logger, entry_level: int) -> int:
        """Move the level of a logger a ``feature_levels`` entry sets across DEBUG.

        The logger crosses with :meth:`_entry_gate_level`, except that the
        run's TRACE leaves a logger whose owner raised it above DEBUG, or set
        it to NOTSET to follow its parent, at the owner's level, and one that
        holds no handler the factory made, because its owner replaced them, as
        it is; the entry's own TRACE does not.

        Args:
            logger: The logger the entry sets.
            entry_level: The number of the entry's level.

        Returns:
            The level the logger's file handlers cross DEBUG with.
        """
        gate_level = cls._entry_gate_level(logger, entry_level)
        # The higher of the level the logger had before a TRACE lowered it and
        # its level now, which its owner may have set since
        own_level = max(
            vars(logger).get("_panther_level_before_trace", logging.NOTSET),
            logger.level,
        )
        follows_the_run = (
            logger.level != logging.NOTSET
            and own_level <= logging.DEBUG
            and any(
                getattr(handler, "_panther_factory", False)
                for handler in logger.handlers
            )
        )
        cls._gate_across_debug(logger, gate_level if follows_the_run else entry_level)
        return gate_level

    @classmethod
    def _relevel_entry_logger(
        cls, logger: logging.Logger, entry_level: int, from_trace: bool
    ) -> None:
        """Take an entry's logger along when the run turns to TRACE or leaves it.

        Between two runs that are not at TRACE nothing moves, and nor does it
        for an entry at TRACE, whose logger is there already. Else the logger
        crosses DEBUG as :meth:`_gate_entry_logger` says; when the run leaves
        TRACE, only if a TRACE had lowered it or it was made at TRACE, so the
        TRACE its owner set on a logger above it stays. The factory's file
        handlers follow: a library logger's go to :meth:`_library_file_level`,
        the others cross DEBUG. The console keeps the entry's level.

        Args:
            logger: A logger a ``feature_levels`` entry sets.
            entry_level: The number of the entry's level.
            from_trace: Whether the run before was at TRACE.
        """
        gate_level = cls._entry_gate_level(logger, entry_level)
        to_trace = gate_level < logging.DEBUG
        if entry_level < logging.DEBUG or not (to_trace or from_trace):
            return
        if to_trace or hasattr(logger, "_panther_level_before_trace"):
            cls._gate_entry_logger(logger, entry_level)
        for handler in cls._factory_file_handlers(logger):
            if cls._is_library(logger):
                handler.setLevel(
                    cls._library_file_level(logger, cls._console_level_of(logger))
                )
            else:
                cls._gate_across_debug(handler, gate_level)

    @classmethod
    def _relevel_console(
        cls,
        level_changed: bool,
        previous_entries: Dict[str, Any],
        from_trace: bool = False,
    ) -> None:
        """Re-level the loggers a new run level or new feature entries reach.

        When the run's level changed, each logger no feature entry sets moves:
        its level, its console and its files. The root logger's console handler
        moves, and so does each console handler the factory made for a logger
        that gets no level from :meth:`_feature_console_level` under the current
        ``feature_levels``. While ``quiet_console`` runs, a moved handler stays
        at its floor and takes the level when the block exits. Each logger whose
        console handler moves, the root included, crosses DEBUG as
        :meth:`_gate_across_debug` says with the more verbose of the console
        level and the run's level (:meth:`_file_level`), except that a TRACE
        level leaves a logger other than the root whose owner raised it above
        DEBUG (a tracker that silences itself at CRITICAL) at the owner's
        level; its console still moves. The root's factory file handlers take
        the run's level, as a new root file handler does. The file handlers
        the factory gave such a logger, other than the root, are set from the
        run's level as ``update_all_feature_levels`` sets them: a library
        logger's at the run's level, the others at the run's level
        when ``debug_file_logging`` is off, and else across DEBUG with it.
        Handlers the factory did not make, such as a test case's, keep their
        levels. A logger a feature entry sets keeps its console level; it and
        its factory file handlers move only when the run turns to TRACE or
        leaves it, as :meth:`_relevel_entry_logger` says.

        Whether the run's level changed or not, a logger whose entry was added
        or changed takes the entry's level (:meth:`_take_entry_level`), and one
        whose entry was dropped moves as a logger no entry sets does. A TRACE
        that lowered the latter is undone first, so a logger its owner raised
        above DEBUG goes back to the owner's level.

        Args:
            level_changed: Whether the consoles' or the log files' level is
                another one than before.
            previous_entries: The ``feature_levels`` entries before the change.
            from_trace: Whether the log files' level was TRACE before.
        """
        level = cls._configured_level()
        file_level = cls._configured_file_level()
        if level is None or file_level is None:
            return
        # A logger crosses DEBUG with the more verbose of the two, so its
        # log file can take the run's TRACE under a flag's DEBUG
        gate_level = min(level, file_level)
        if level_changed:
            root = logging.root
            root_console = cls._handler_cache.get("console")
            if root_console is not None and root_console in root.handlers:
                cls._set_console_level(root_console, level)
                cls._gate_across_debug(root, gate_level)
            for handler in root.handlers:
                if getattr(handler, "_panther_factory", False) and isinstance(
                    handler, logging.FileHandler
                ):
                    handler.setLevel(file_level)
        debug_file_logging = cls._config.get("debug_file_logging", True)
        for logger in cls._made_loggers():
            if not hasattr(logger, "_panther_configured"):
                continue
            factory_handlers = [
                handler
                for handler in logger.handlers
                if getattr(handler, "_panther_factory", False)
            ]
            consoles = [
                handler
                for handler in factory_handlers
                if cls._is_console_handler(handler)
            ]
            if not consoles:
                continue
            feature = getattr(logger, "_panther_feature", None)
            entry_level = cls._feature_console_level(logger.name, feature)
            entry_changed = entry_level != cls._feature_console_level(
                logger.name, feature, previous_entries
            )
            if entry_level is not None:
                if entry_changed:
                    cls._take_entry_level(logger, entry_level)
                else:
                    cls._relevel_entry_logger(logger, entry_level, from_trace)
                continue
            if not (level_changed or entry_changed):
                continue
            if entry_changed and hasattr(logger, "_panther_level_before_trace"):
                cls._gate_across_debug(logger, logging.DEBUG)
            if gate_level >= logging.DEBUG or logger.level <= logging.DEBUG:
                # A TRACE level leaves a logger whose owner raised it above
                # DEBUG at the owner's level
                cls._gate_across_debug(logger, gate_level)
            for handler in consoles:
                cls._set_console_level(handler, level)
            for handler in factory_handlers:
                if not isinstance(handler, logging.FileHandler):
                    continue
                if cls._is_library(logger) or not debug_file_logging:
                    handler.setLevel(file_level)
                else:
                    cls._gate_across_debug(handler, file_level)

    @classmethod
    def _take_entry_level(cls, logger: logging.Logger, entry_level: int) -> None:
        """Give a logger the level of a ``feature_levels`` entry it now has.

        Its factory console handlers take the level, held at the floor while
        ``quiet_console`` runs. The logger and its factory file handlers move
        as ``update_all_feature_levels`` moves them.

        Args:
            logger: A logger the factory configured.
            entry_level: The number of the entry's level.
        """
        gate_level = cls._gate_entry_logger(logger, entry_level)
        for handler in logger.handlers:
            if getattr(handler, "_panther_factory", False) and cls._is_console_handler(
                handler
            ):
                cls._set_console_level(handler, entry_level)
        for handler in cls._factory_file_handlers(logger):
            if cls._is_library(logger):
                handler.setLevel(cls._library_file_level(logger, entry_level))
            elif not cls._config.get("debug_file_logging", True):
                handler.setLevel(entry_level)
            else:
                cls._gate_across_debug(handler, gate_level)

    @classmethod
    def _gate_across_debug(
        cls, target: Union[logging.Logger, logging.Handler], level: int
    ) -> None:
        """Move a logger's or file handler's level across DEBUG, and only across it.

        A level below DEBUG (TRACE) lowers ``target`` to it, and ``target``
        keeps the level it had, unless that was already below DEBUG. A level of
        DEBUG or above puts a ``target`` that sits below DEBUG back at the level
        it kept, or at DEBUG when it kept none, and leaves any other level
        alone, such as the level an observer or a test case set on its own
        logger. Either way it drops the level it kept, so the level an owner
        sets later is not replaced by an old one.
        """
        if level < logging.DEBUG:
            if not logging.NOTSET < target.level < logging.DEBUG:
                target._panther_level_before_trace = target.level
            target.setLevel(level)
            return
        before = vars(target).pop("_panther_level_before_trace", logging.NOTSET)
        if logging.NOTSET < target.level < logging.DEBUG:
            target.setLevel(before if before >= logging.DEBUG else logging.DEBUG)

    @staticmethod
    def _made_loggers() -> List[logging.Logger]:
        """List the loggers in logging's table, the root logger left out.

        The table is read under logging's lock, which logging takes to add a
        logger and ``get_logger`` to configure one: a logger another thread is
        making is on the list with its console handler, or it reads the settings
        as they are after this call. The placeholders, the entries logging keeps
        for the missing parents of dotted names, are left out.

        Returns:
            The loggers. The lock is free again when they are returned.
        """
        with logging._lock:  # type: ignore[attr-defined]
            return [
                logger
                for logger in logging.Logger.manager.loggerDict.values()
                if not isinstance(logger, logging.PlaceHolder)
            ]

    @classmethod
    def _console_handlers(cls) -> List[logging.Handler]:
        """List the root console handler and the configured loggers' stream handlers."""
        handlers = []
        root_console = cls._handler_cache.get("console")
        if root_console is not None and root_console in logging.getLogger().handlers:
            handlers.append(root_console)
        for logger in cls._made_loggers():
            if hasattr(logger, "_panther_configured"):
                handlers.extend(
                    handler
                    for handler in logger.handlers
                    if cls._is_console_handler(handler)
                )
        return handlers

    @classmethod
    def _handler_targets(cls) -> List[logging.Logger]:
        """List the loggers whose file and statistics handlers the factory keeps.

        They are the root logger and every logger ``get_logger`` configured
        that is not disabled and still holds a handler the factory made.
        """
        return [logging.root] + [
            logger
            for logger in cls._made_loggers()
            if hasattr(logger, "_panther_configured") and cls._keeps_handlers_of(logger)
        ]

    @staticmethod
    def _keeps_handlers_of(logger: logging.Logger) -> bool:
        """Tell whether the factory still keeps a configured logger's handlers.

        Args:
            logger: A logger ``get_logger`` configured.

        Returns:
            False for a disabled logger, and for one that holds no handler the
            factory made, because its owner replaced them.
        """
        return not logger.disabled and any(
            getattr(handler, "_panther_factory", False) for handler in logger.handlers
        )

    @classmethod
    def _reapply_handlers(cls) -> None:
        """Give every target logger the current file and statistics handlers."""
        for logger in cls._handler_targets():
            cls._sync_file_and_statistics_handlers(logger)

    @classmethod
    def _sync_file_and_statistics_handlers(
        cls,
        logger: logging.Logger,
        skip_missing_folder: bool = False,
    ) -> None:
        """Give a logger the factory's current file and statistics handlers.

        When the logger has no file handler the factory made on the configured
        ``output_file``, one is added at :meth:`_panther_file_level`. The root
        logger's is added at the run's level (:meth:`_file_level`) instead,
        and a library logger's (:meth:`_is_library`) at
        :meth:`_library_file_level`, whatever ``debug_file_logging``, so a
        record below the run's level leaves the log and every other record
        reaches it. Only then
        is each file handler the factory made on another file removed and
        closed, so a logger whose new file cannot be opened keeps its old one.
        A file handler already on the configured file keeps its level. One that
        another thread adds while this call opens the file stays too, at the
        more verbose of its level and this call's. When the configured file
        changes meanwhile, the logger is given that one. While
        statistics are on, the statistics handler is added if the logger lacks
        it. Console handlers, and handlers the factory did not make, are left
        alone.

        Args:
            logger: The logger.
            skip_missing_folder: Whether to leave the logger without a file
                handler, with a WARNING on the root logger, when a folder on
                the way to the ``output_file`` is missing. A later call for
                the same file then tries it again and, while that lasts, skips
                it too, without the WARNING, so that this logger does not stop
                a change every logger gets. That ends once the logger gets a
                file handler.

        Raises:
            OSError: When ``output_file`` cannot be opened, unless a folder is
                missing and the logger skips it.
        """
        # Made absolute when it was configured, as a handler's baseFilename is
        current = cls._config.get("output_file") or None
        factory_file_handlers = cls._factory_file_handlers(logger)
        has_current = any(
            handler.baseFilename == current for handler in factory_file_handlers
        )

        if current is not None and not has_current:
            try:
                file_handler = _LogFileHandler(current, mode="a")
            except FileNotFoundError as error:
                if getattr(logger, "_panther_skipped_file", None) != current:
                    if not skip_missing_folder:
                        raise
                    # Marked before the warning: a handler of the root logger
                    # that asks for this logger must not warn again.
                    # logging.warning would give a root logger that has no
                    # handler one for good
                    logger._panther_skipped_file = current
                    logging.root.warning(
                        "The log file cannot be opened: logger %s writes to no "
                        "log file, and what the loggers made earlier write to it "
                        "is lost too if it was deleted: %s",
                        logger.name,
                        error,
                    )
            else:
                file_handler.setFormatter(cls._create_file_formatter())
                file_handler._panther_factory = True
                # While the file was opened, another thread may have given it to
                # this logger: look again before adding, under the lock
                # addHandler takes too. Not under a lock of the factory's own:
                # logging.config holds logging's lock while it asks for loggers,
                # so two threads could each hold one lock and wait for the other.
                # The level is read under it too: a change of the levels lists
                # the loggers under it, and so finds the handler or comes first
                with logging._lock:  # type: ignore[attr-defined]
                    console_level = cls._console_level_of(logger)
                    if logger is logging.root:
                        file_level = cls._file_level()
                    elif cls._is_library(logger):
                        file_level = cls._library_file_level(logger, console_level)
                    else:
                        file_level = cls._panther_file_level(logger, console_level)
                    file_handler.setLevel(file_level)
                    for handler in cls._factory_file_handlers(logger):
                        if handler.baseFilename == current:
                            # The other thread may not know a feature's level
                            handler.setLevel(min(handler.level, file_level))
                            has_current = True
                    if not has_current:
                        logger.addHandler(file_handler)
                if has_current:
                    file_handler.close()
                vars(logger).pop("_panther_skipped_file", None)
                if (cls._config.get("output_file") or None) != current:
                    # Another thread moved or released the log file meanwhile,
                    # and may have passed this logger before the handler was on
                    # it. Looked at after the add: whatever changes later finds
                    # the handler
                    cls._sync_file_and_statistics_handlers(logger, skip_missing_folder)
                    return

        for handler in factory_file_handlers:
            if handler.baseFilename != current:
                logger.removeHandler(handler)
                handler.close()

        statistics_handler = getattr(cls, "_statistics_handler", None)
        if statistics_handler is not None and statistics_handler not in logger.handlers:
            logger.addHandler(statistics_handler)

    @staticmethod
    def _factory_file_handlers(logger: logging.Logger) -> List[logging.FileHandler]:
        """Return the file handlers of a logger that the factory made."""
        return [
            handler
            for handler in logger.handlers
            if getattr(handler, "_panther_factory", False)
            and isinstance(handler, logging.FileHandler)
        ]

    @staticmethod
    def _is_library(logger: logging.Logger) -> bool:
        """Tell whether a logger is a library's, not this package's.

        It is when the first dotted part of its name is a loaded module whose
        file is outside this package, or that has no file (a built-in or
        namespace module). A library names its logger after its module, so
        docker.auth, urllib3.connectionpool and asyncio are; this package's
        loggers, named "panther.<module>" or after a class, are not, and
        neither are those of a package installed in place from inside this one
        (ivy_lsp, from the panther_ivy submodule). The Ivy engine, ``ivy``, is
        installed into site-packages, so its loggers are a library's.

        Args:
            logger: The logger.

        Returns:
            True for a library's logger.
        """
        module = sys.modules.get(logger.name.partition(".")[0])
        if module is None:
            return False
        path = getattr(module, "__file__", None)
        return not path or not os.path.abspath(path).startswith(_PANTHER_DIR + os.sep)

    @classmethod
    def _library_file_level(cls, logger: logging.Logger, console_level: int) -> int:
        """Return the level of a library logger's file handlers.

        The run's level (:meth:`_file_level`, not the level a CLI flag holds
        the consoles at), or the level ``feature_levels`` sets for the
        logger's console when that is more verbose, so a run that asks for
        docker_operations at DEBUG still writes docker's DEBUG lines. The
        console's level tells which entry counts when both the logger's passed
        feature and the one the registry gives its name have one.

        Args:
            logger: A library's logger.
            console_level: The logger's console level. It counts only when a
                ``feature_levels`` entry sets the logger.

        Returns:
            The level.
        """
        level = cls._file_level()
        if (
            cls._feature_console_level(
                logger.name, getattr(logger, "_panther_feature", None)
            )
            is None
        ):
            return level
        return min(level, console_level)

    @classmethod
    def _panther_file_level(cls, logger: logging.Logger, console_level: int) -> int:
        """Return the level of a PANTHER logger's file handlers.

        A logger a ``feature_levels`` entry sets has its file at its console
        level, or, with ``debug_file_logging`` on, at DEBUG or the run's TRACE
        when that is more verbose; any other logger's file takes the run's level
        (:meth:`_file_level`) the same way, whatever level a CLI flag holds
        its console at.

        Args:
            logger: A logger of this package.
            console_level: The logger's console level.

        Returns:
            The level.
        """
        if (
            cls._feature_console_level(
                logger.name, getattr(logger, "_panther_feature", None)
            )
            is None
        ):
            console_level = cls._file_level()
        else:
            console_level = cls._entry_gate_level(logger, console_level)
        if cls._config.get("debug_file_logging", True):
            return min(logging.DEBUG, console_level)
        return console_level

    @classmethod
    def _console_level_of(cls, logger: logging.Logger) -> int:
        """Return the console level a logger's new file handler is set from."""
        for handler in logger.handlers:
            if getattr(handler, "_panther_factory", False) and cls._is_console_handler(
                handler
            ):
                return cls._quiet_console_saved.get(handler, handler.level)
        if logger is logging.root:
            return level_number(cls._config.get("level", "INFO"))
        return cls._get_effective_level(logger.name)

    @classmethod
    def release_output_file(cls, output_file: Union[str, os.PathLike]) -> None:
        """Stop the loggers the factory made from writing to a log file.

        When ``output_file``, made absolute, is the factory's configured
        ``output_file`` (made absolute when it was configured, so a relative
        path passed after a change of the working directory names another
        file), clears it from the factory's configuration, then
        removes and closes the file handlers the factory gave the root logger
        and the loggers it configured. Until a later ``initialize`` sets an
        ``output_file`` again, no logger the factory makes or made writes to a
        log file. Console and statistics handlers are kept. When the factory
        holds another file, or none, nothing changes, so releasing a finished
        log never takes a later log away from the loggers.

        Args:
            output_file: The log file to release.
        """
        configured = cls._config.get("output_file")
        if not configured or configured != os.path.abspath(os.fspath(output_file)):
            return
        cls._config["output_file"] = None
        cls._reapply_handlers()

    @staticmethod
    def close_log_files(folder: Union[str, os.PathLike]) -> None:
        """Close the loggers' open log files in a folder until their next line.

        Every logger has its own handler on the run's log, and every test case
        has files of its own, so the open files would grow with each test. The
        handlers stay: logging opens a file it appends to again at the next
        record, under the lock that closing takes too, so a line another
        thread writes meanwhile is kept. A file opened in another mode stays
        open: opening it again would lose what it holds.

        Args:
            folder: The folder whose files are closed, with those of the
                folders in it.
        """
        inside = os.path.join(os.path.abspath(os.fspath(folder)), "")
        for logger in [logging.root, *list(logging.root.manager.loggerDict.values())]:
            # A placeholder for a name that only has children has no handlers
            for handler in list(getattr(logger, "handlers", ())):
                if (
                    isinstance(handler, logging.FileHandler)
                    and handler.stream is not None
                    and handler.mode == "a"
                    and handler.baseFilename.startswith(inside)
                ):
                    # The last flush can fail, as on a full disk; the file is
                    # closed all the same
                    with contextlib.suppress(OSError, ValueError):
                        handler.close()

    # Statistics Support
    @classmethod
    def enable_statistics(cls, config: Dict[str, Any]) -> None:
        """Enable log statistics collection with configuration.

        The one statistics handler goes to the root logger and to every logger
        the factory configured, and ``get_logger`` gives it to each logger it
        configures later.

        Args:
            config: Statistics configuration dictionary containing:
                - enabled: Whether to enable statistics collection
                - buffer_size: Size of message buffer
                - track_performance: Whether to track performance metrics
                - handler_type: Type of handler ('standard' or 'buffered')
        """
        # Avoid circular import by importing here
        from .log_statistics_collector import LogStatisticsCollector
        from .log_statistics_handler import create_statistics_handler

        if not config.get("enabled", False):
            cls.disable_statistics()
            return

        if hasattr(cls, "_statistics_collector"):
            # Statistics already enabled, update configuration if needed
            return

        # Create statistics collector
        buffer_size = config.get("buffer_size", 1000)
        track_performance = config.get("track_performance", True)
        cls._statistics_collector = LogStatisticsCollector(
            buffer_size=buffer_size, track_performance=track_performance
        )

        # Create statistics handler
        handler_type = config.get("handler_type", "standard")
        handler_config = {
            "level": logging.NOTSET,  # Capture all messages
        }

        if handler_type == "buffered":
            handler_config.update(
                {
                    "buffer_size": config.get("handler_buffer_size", 100),
                    "flush_interval": config.get("flush_interval", 1.0),
                }
            )

        statistics_handler = create_statistics_handler(
            cls._statistics_collector, handler_type=handler_type, **handler_config
        )
        # Every logger shares this one handler: a logger's owner must not close it
        statistics_handler._panther_factory = True
        statistics_handler._panther_shared = True
        cls._statistics_handler = statistics_handler

        # Add the statistics handler to the root logger and to every logger
        # the factory configured
        cls._reapply_handlers()

    @classmethod
    def disable_statistics(cls) -> None:
        """Disable log statistics collection.

        The statistics handler leaves every logger that holds it, the root
        logger included, and is then closed once.
        """
        if hasattr(cls, "_statistics_handler"):
            statistics_handler = cls._statistics_handler
            delattr(cls, "_statistics_handler")
            loggers = [logging.root] + [
                logger
                for logger in list(logging.Logger.manager.loggerDict.values())
                if isinstance(logger, logging.Logger)
            ]
            for logger in loggers:
                if statistics_handler in logger.handlers:
                    logger.removeHandler(statistics_handler)

            # Close and cleanup handler
            statistics_handler.close()

        if hasattr(cls, "_statistics_collector"):
            delattr(cls, "_statistics_collector")


# Add TRACE level support
TRACE = 5
logging.addLevelName(TRACE, "TRACE")


def trace(self, message, *args, **kwargs):
    """Log a message at TRACE level.

    It takes a message, its arguments and the keywords ``Logger.debug`` takes,
    and its record names the code that called it, as a DEBUG record does; a
    ``stacklevel`` counts from there. On Python 3.10, with one that goes past
    the end of the stack, the record names this function.
    """
    # One frame more: this function's own. Through log(), not _log(): Python 3.10
    # finds the caller by a fixed number of logging's frames, 3.11 and later by
    # their file, and only behind log() do both count this frame as one
    stacklevel = kwargs.pop("stacklevel", 1) + 1
    self.log(TRACE, message, *args, stacklevel=stacklevel, **kwargs)


logging.Logger.trace = trace


def level_number(name: str, default: Optional[int] = None) -> int:
    """Return the number of a logging level name, TRACE included.

    Args:
        name: A level name, such as "TRACE" or "info"; its case is ignored. It
            must be a str.
        default: The number to return for a name that is not a level. When it
            is None, such a name raises.

    Returns:
        int: The level's number: 5 for TRACE, 10 for DEBUG, 20 for INFO and so on.

    Raises:
        ValueError: If ``name`` is not a level name and ``default`` is None.
        AttributeError: If ``name`` has no ``upper()``, such as None or a
            level number, whatever ``default`` is.
    """
    number = logging.getLevelName(name.upper())
    if isinstance(number, int):
        return number
    if default is None:
        raise ValueError(f"Unknown log level: {name!r}")
    return default


# Initialize LoggerFactory with default colors as soon as the module is imported
# This ensures that any early components get colored output by default
LoggerFactory._ensure_early_initialization()

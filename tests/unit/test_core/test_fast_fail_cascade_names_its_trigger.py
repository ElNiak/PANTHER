"""A cascade's log lines name the error that triggered it.

When an error brings the count of its category's recent errors inside the
cascade window to the threshold or past it, ``FastFailHandler.handle_error``
logs a CRITICAL "ERROR CASCADE DETECTED" line and, unless the error is CRITICAL
itself, logs the cascade in its place. Each cascade line ends with
``triggered_by=`` and the triggering error's category, severity, message and
context, so its message is not lost. A CRITICAL trigger is not replaced: it has
one cascade line, and its own CRITICAL line carries no ``triggered_by=`` and
names it as the cascade line does. The handler keeps a copy of it as its
critical error; what it raises is the trigger itself.

A trigger whose context cannot be printed is named by its class and message
instead, and one whose message cannot be printed by its class alone. Each
fallback logs one WARNING with the traceback, so a trigger named by its class
alone comes after two WARNINGs. With fast-fail off, ``handle_error`` returns
True whatever part of a PantherException trigger cannot be printed. An error
that starts no cascade is not named this way: if its message or context cannot
be printed, ``handle_error`` raises what printing it raises, and so it does for
an error that is not a PantherException and whose message cannot be printed.
"""

import logging

import pytest

from panther.core.exceptions.fast_fail import (
    ErrorCategory,
    ErrorSeverity,
    FastFailHandler,
    PantherException,
)

_NAMED_BY_CLASS = "PantherException (message cannot be printed)"


class _RecordingHandler(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        """Accept records at every level."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Store the record."""
        self.records.append(record)


def _handler_and_records():
    """Return a fast-fail handler and the list its logger's records go to.

    The logger is built directly, not through ``logging.getLogger``. Once
    ``panther.core.utils`` is imported, LoggerFactory patches ``getLogger``, and
    the first time it hands out a named logger it clears that logger's handlers
    and turns its propagation off. A logger built directly never passes through
    that patch, so the recorder added here stays attached.
    """
    recorder = _RecordingHandler()
    logger = logging.Logger("fast_fail_cascade_names_its_trigger", logging.DEBUG)
    logger.addHandler(recorder)
    return FastFailHandler(enabled=True, logger=logger), recorder.records


def _timeout(message, severity=ErrorSeverity.MEDIUM):
    """Return a TIMEOUT error with ``message``, ``severity`` and one context key."""
    return PantherException(
        message, severity, ErrorCategory.TIMEOUT, {"service": "server"}
    )


def _messages(records, level):
    """Return the messages of the records at ``level``."""
    return [r.getMessage() for r in records if r.levelno == level]


def _fields(error):
    """Return what the handler's copy of an error shares with the error.

    The handler keeps a copy of an error without its traceback; the copy has
    the error's class, arguments and attributes (severity, category, context
    and timestamp).
    """
    return type(error), error.args, vars(error)


def test_both_cascade_lines_name_a_medium_trigger():
    """The third TIMEOUT error starts a cascade whose two lines name it."""
    handler, records = _handler_and_records()
    for _ in range(2):
        handler.handle_error(_timeout("earlier"), raise_on_critical=False)

    result = handler.handle_error(_timeout("the trigger"), raise_on_critical=False)

    assert result is False
    criticals = _messages(records, logging.CRITICAL)
    errors = _messages(records, logging.ERROR)
    assert len(criticals) == 1
    assert criticals[0].startswith("ERROR CASCADE DETECTED: [CASCADE] HIGH:")
    assert len(errors) == 1
    assert errors[0].startswith("[CASCADE] HIGH:")
    named = "triggered_by=[TIMEOUT] MEDIUM: the trigger (service=server))"
    assert criticals[0].endswith(named)
    assert errors[0].endswith(named)
    assert len(_messages(records, logging.WARNING)) == 2
    assert handler.critical_error is None


def test_a_critical_trigger_is_named_and_keeps_its_own_line():
    """A CRITICAL trigger is named in the cascade line and still logs itself."""
    handler, records = _handler_and_records()
    for _ in range(2):
        handler.handle_error(_timeout("earlier"), raise_on_critical=False)
    trigger = _timeout("the trigger", ErrorSeverity.CRITICAL)

    result = handler.handle_error(trigger, raise_on_critical=False)

    assert result is False
    criticals = _messages(records, logging.CRITICAL)
    assert len(criticals) == 2
    assert criticals[0].startswith("ERROR CASCADE DETECTED: [CASCADE] HIGH:")
    assert criticals[0].endswith(
        "triggered_by=[TIMEOUT] CRITICAL: the trigger (service=server))"
    )
    assert criticals[1] == "[TIMEOUT] CRITICAL: the trigger (service=server)"
    assert _messages(records, logging.ERROR) == []
    assert _fields(handler.critical_error) == _fields(trigger)


class _Unprintable:
    """A context value that cannot be turned into text."""

    def __str__(self):
        """Refuse to print."""
        raise RuntimeError("cannot print")

    __repr__ = __str__


_UNFORMATTED = (
    "Could not format the error that triggered the cascade; "
    "naming it by class and message only"
)


def test_a_trigger_that_cannot_be_printed_is_named_by_class_and_message():
    """A trigger whose context cannot be printed still lets handle_error return."""
    handler, records = _handler_and_records()
    handler.enabled = False
    for _ in range(2):
        handler.handle_error(_timeout("earlier"), raise_on_critical=False)
    trigger = PantherException(
        "the trigger",
        ErrorSeverity.MEDIUM,
        ErrorCategory.TIMEOUT,
        {"service": _Unprintable()},
    )

    result = handler.handle_error(trigger, raise_on_critical=False)

    assert result is True
    unformatted = [
        r
        for r in records
        if r.levelno == logging.WARNING and r.exc_info and r.exc_info[0] is RuntimeError
    ]
    assert len(unformatted) == 1
    assert unformatted[0].getMessage() == _UNFORMATTED
    criticals = _messages(records, logging.CRITICAL)
    errors = _messages(records, logging.ERROR)
    assert len(criticals) == 1
    assert len(errors) == 1
    named = "triggered_by=PantherException: the trigger)"
    assert criticals[0].endswith(named)
    assert errors[0].endswith(named)
    assert handler.critical_error is None


def _fallback_warnings(records):
    """Return the WARNING records that carry a RuntimeError traceback."""
    return [
        r
        for r in records
        if r.levelno == logging.WARNING and r.exc_info and r.exc_info[0] is RuntimeError
    ]


def _critical_trigger_after_two_timeouts(handler):
    """Log two MEDIUM TIMEOUT errors, then return a CRITICAL one to trigger.

    The returned error's context cannot be printed; its message can.
    """
    for _ in range(2):
        handler.handle_error(_timeout("earlier"), raise_on_critical=False)
    return PantherException(
        "the trigger",
        ErrorSeverity.CRITICAL,
        ErrorCategory.TIMEOUT,
        {"service": _Unprintable()},
    )


def test_a_trigger_whose_message_cannot_be_printed_is_named_by_class():
    """A trigger whose message cannot be printed is named by its class alone."""
    handler, records = _handler_and_records()
    handler.enabled = False
    for _ in range(2):
        handler.handle_error(_timeout("earlier"), raise_on_critical=False)
    trigger = _timeout(_Unprintable())

    result = handler.handle_error(trigger, raise_on_critical=False)

    assert result is True
    assert [r.getMessage() for r in _fallback_warnings(records)] == [
        _UNFORMATTED,
        "Could not print the message of the error that triggered the cascade; "
        "naming it by class only",
    ]
    criticals = _messages(records, logging.CRITICAL)
    errors = _messages(records, logging.ERROR)
    assert len(criticals) == 1
    assert len(errors) == 1
    named = f"triggered_by={_NAMED_BY_CLASS})"
    assert criticals[0].endswith(named)
    assert errors[0].endswith(named)
    assert handler.critical_error is None


def test_a_critical_trigger_that_cannot_be_printed_keeps_its_own_line():
    """A CRITICAL trigger that cannot be printed logs its own line by its name."""
    handler, records = _handler_and_records()
    trigger = _critical_trigger_after_two_timeouts(handler)

    result = handler.handle_error(trigger, raise_on_critical=False)

    assert result is False
    assert len(_fallback_warnings(records)) == 1
    criticals = _messages(records, logging.CRITICAL)
    assert len(criticals) == 2
    assert criticals[0].startswith("ERROR CASCADE DETECTED: [CASCADE] HIGH:")
    assert criticals[0].endswith("triggered_by=PantherException: the trigger)")
    assert criticals[1] == "PantherException: the trigger"
    assert _messages(records, logging.ERROR) == []
    assert _fields(handler.critical_error) == _fields(trigger)


def test_a_critical_trigger_that_cannot_be_printed_is_raised_itself():
    """With raise_on_critical, the CRITICAL trigger itself is what is raised."""
    handler, _ = _handler_and_records()
    trigger = _critical_trigger_after_two_timeouts(handler)

    with pytest.raises(PantherException) as info:
        handler.handle_error(trigger, raise_on_critical=True)

    assert info.value is trigger
    assert _fields(handler.critical_error) == _fields(trigger)


def test_a_trigger_that_cannot_be_printed_stops_the_operation_with_fast_fail_on():
    """With fast-fail on, the cascade that replaces the trigger stops the operation."""
    handler, records = _handler_and_records()
    for _ in range(2):
        handler.handle_error(_timeout("earlier"), raise_on_critical=False)
    trigger = PantherException(
        "the trigger",
        ErrorSeverity.MEDIUM,
        ErrorCategory.TIMEOUT,
        {"service": _Unprintable()},
    )

    result = handler.handle_error(trigger, raise_on_critical=False)

    assert result is False
    assert len(_fallback_warnings(records)) == 1
    errors = _messages(records, logging.ERROR)
    assert len(errors) == 1
    assert errors[0].endswith("triggered_by=PantherException: the trigger)")
    assert handler.critical_error is None


def test_a_critical_trigger_whose_message_cannot_be_printed_keeps_its_own_line():
    """A CRITICAL trigger whose message cannot be printed logs its class alone."""
    handler, records = _handler_and_records()
    for _ in range(2):
        handler.handle_error(_timeout("earlier"), raise_on_critical=False)
    trigger = _timeout(_Unprintable(), ErrorSeverity.CRITICAL)

    result = handler.handle_error(trigger, raise_on_critical=False)

    assert result is False
    assert len(_fallback_warnings(records)) == 2
    criticals = _messages(records, logging.CRITICAL)
    assert len(criticals) == 2
    assert criticals[0].endswith(f"triggered_by={_NAMED_BY_CLASS})")
    assert criticals[1] == _NAMED_BY_CLASS
    assert _messages(records, logging.ERROR) == []
    assert _fields(handler.critical_error) == _fields(trigger)


def test_a_trigger_whose_message_cannot_be_printed_stops_the_operation():
    """With fast-fail on, a trigger whose message cannot be printed is replaced too.

    The cascade that replaces it stops the operation and names it by its class.
    """
    handler, records = _handler_and_records()
    for _ in range(2):
        handler.handle_error(_timeout("earlier"), raise_on_critical=False)
    trigger = _timeout(_Unprintable())

    result = handler.handle_error(trigger, raise_on_critical=False)

    assert result is False
    assert len(_fallback_warnings(records)) == 2
    errors = _messages(records, logging.ERROR)
    assert len(errors) == 1
    assert errors[0].endswith(f"triggered_by={_NAMED_BY_CLASS})")
    assert handler.critical_error is None


def test_with_fast_fail_off_a_critical_trigger_that_cannot_be_printed_goes_on():
    """With fast-fail off, the run goes on past it, as past a printable one."""
    handler, _ = _handler_and_records()
    handler.enabled = False
    trigger = _critical_trigger_after_two_timeouts(handler)

    result = handler.handle_error(trigger, raise_on_critical=False)

    assert result is True
    assert _fields(handler.critical_error) == _fields(trigger)


@pytest.mark.parametrize(
    "severity",
    [ErrorSeverity.CRITICAL, ErrorSeverity.MEDIUM],
    ids=["critical", "medium"],
)
def test_an_error_outside_a_cascade_that_cannot_be_printed_raises(severity):
    """An error that starts no cascade is not named: printing it raises."""
    handler, records = _handler_and_records()
    error = PantherException(
        "the error", severity, ErrorCategory.TIMEOUT, {"service": _Unprintable()}
    )

    with pytest.raises(RuntimeError, match="cannot print"):
        handler.handle_error(error, raise_on_critical=False)

    assert _fallback_warnings(records) == []
    assert handler.critical_error is None


@pytest.mark.parametrize(
    "severity",
    [ErrorSeverity.CRITICAL, ErrorSeverity.MEDIUM],
    ids=["critical", "medium"],
)
def test_an_error_outside_a_cascade_whose_message_cannot_be_printed_raises(severity):
    """An error that starts no cascade is not named by its class: printing raises."""
    handler, records = _handler_and_records()

    with pytest.raises(RuntimeError, match="cannot print"):
        handler.handle_error(
            _timeout(_Unprintable(), severity), raise_on_critical=False
        )

    assert _fallback_warnings(records) == []
    assert handler.critical_error is None


class _UnprintableError(Exception):
    """An error that is not a PantherException and cannot be turned into text."""

    def __str__(self):
        """Refuse to print."""
        raise RuntimeError("cannot print")


def test_an_error_that_is_not_a_panther_exception_and_cannot_be_printed_raises():
    """Such an error is turned into a PantherException by its text, which raises."""
    handler, records = _handler_and_records()

    with pytest.raises(RuntimeError, match="cannot print"):
        handler.handle_error(_UnprintableError(), raise_on_critical=False)

    assert _fallback_warnings(records) == []
    assert handler.critical_error is None

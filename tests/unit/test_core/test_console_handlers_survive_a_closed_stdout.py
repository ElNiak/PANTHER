"""PANTHER's console handlers keep logging once the stdout they were made with closes.

A logger's console handler is made with the ``sys.stdout`` of its first
request, which can be a stream that closes later: an in-process CLI run's
output, a test's capture, or a file a tool put in stdout's place. Its records
after that go to the current stdout, with no "Logging error" report, while a
handler whose stream is still open keeps writing there. A handler moved this
way follows the console stream from then on, so it leaves a redirect's buffer
when the redirect ends. While there is no usable stdout it writes to stderr if
its own stream is gone, and a record nothing can take or report raises nothing.
A line with a character its stream's encoding cannot hold is printed all the same.
"""

import contextlib
import io
import logging
import sys
import uuid
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner

from panther.core.utils.logger_factory import LoggerFactory

LOGGING_ERROR = "--- Logging error ---"


def _drop_handlers(*loggers):
    """Remove and close every handler of the given loggers."""
    for logger in loggers:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def _marker(text):
    """Return ``text`` with a suffix no other line in the run holds."""
    return f"{text} {uuid.uuid4().hex}"


def _console_handler(logger):
    """Return the one handler of ``logger`` that writes to a stream, not a file."""
    (handler,) = [
        handler
        for handler in logger.handlers
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
    ]
    return handler


def _logger_made_on(stream, monkeypatch):
    """Return a set-up factory logger and a logger made while stdout was ``stream``.

    The factory first sets itself up on the test's own stdout, so only the
    second logger's handler holds ``stream``. Stdout is back to the test's own
    when this returns. The caller drops the handlers of both returned loggers.

    Returns:
        The set-up logger and the logger made on ``stream``.
    """
    first = LoggerFactory.get_logger(f"closed_stdout_probe.first_{uuid.uuid4().hex}")
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", stream)
        logger = LoggerFactory.get_logger(
            f"closed_stdout_probe.explicit_{uuid.uuid4().hex}"
        )
    return first, logger


def _logger_on_a_closed_stdout(monkeypatch):
    """Return a factory logger made while stdout was a stream that is closed now.

    That stream is a text wrapper over bytes, as an in-process CLI run's
    stdout is: once closed, both writing and flushing it raise, where a closed
    ``StringIO`` takes a flush.

    Returns:
        The set-up logger and the logger whose stream is closed.
    """
    gone = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    first, logger = _logger_made_on(gone, monkeypatch)
    gone.close()
    return first, logger


def _logger_on_a_detached_stdout(monkeypatch):
    """Return a factory logger made while stdout was a stream detached since.

    ``sys.stdout = io.TextIOWrapper(sys.stdout.detach(), ...)`` leaves the
    old wrapper in that state: reading its ``closed`` raises ValueError.

    Returns:
        The set-up logger and the logger whose stream is detached.
    """
    gone = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    first, logger = _logger_made_on(gone, monkeypatch)
    gone.detach()
    return first, logger


def test_a_logger_whose_stdout_was_closed_logs_on_the_current_stdout(
    capsys, monkeypatch
):
    """A logger made while stdout was a stream closed since logs on today's stdout."""
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    capsys.readouterr()
    marker = _marker("line after the stdout closed")
    try:
        logger.error(marker)

        captured = capsys.readouterr()
        assert LOGGING_ERROR not in captured.err
        assert captured.out.count(marker) == 1
    finally:
        _drop_handlers(first, logger)


def test_a_logger_whose_stdout_was_detached_logs_on_the_current_stdout(
    capsys, monkeypatch
):
    """A stream whose ``closed`` raises counts as closed, and logging raises nothing."""
    first, logger = _logger_on_a_detached_stdout(monkeypatch)
    capsys.readouterr()
    marker = _marker("line after the stdout was detached")
    try:
        logger.error(marker)

        captured = capsys.readouterr()
        assert LOGGING_ERROR not in captured.err
        assert captured.out.count(marker) == 1
    finally:
        _drop_handlers(first, logger)


def test_flushing_a_handler_whose_stdout_was_closed_raises_nothing(monkeypatch):
    """A console handler on a closed stream skips the flush instead of raising."""
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    try:
        for handler in logger.handlers:
            handler.flush()
    finally:
        _drop_handlers(first, logger)


def test_flushing_a_handler_whose_stdout_was_detached_raises_nothing(monkeypatch):
    """A console handler on a detached stream skips the flush instead of raising."""
    first, logger = _logger_on_a_detached_stdout(monkeypatch)
    try:
        for handler in logger.handlers:
            handler.flush()
    finally:
        _drop_handlers(first, logger)


def test_console_to_takes_a_handler_whose_stdout_was_detached(monkeypatch):
    """console_to points a handler on a detached stream at its own, raising nothing."""
    first, logger = _logger_on_a_detached_stdout(monkeypatch)
    sink = io.StringIO()
    marker = _marker("line inside the block")
    try:
        with LoggerFactory.console_to(sink):
            logger.error(marker)

        assert sink.getvalue().count(marker) == 1
    finally:
        _drop_handlers(first, logger)


def test_a_moved_handler_leaves_a_redirect_when_the_redirect_ends(capsys, monkeypatch):
    """A handler moved into a redirect's buffer writes to stdout once it ends."""
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    capsys.readouterr()
    buffer = io.StringIO()
    inside = _marker("line inside the redirect")
    after = _marker("line after the redirect")
    try:
        with contextlib.redirect_stdout(buffer):
            logger.error(inside)
        logger.error(after)

        captured = capsys.readouterr()
        assert buffer.getvalue().count(inside) == 1
        assert after not in buffer.getvalue()
        assert captured.out.count(after) == 1
    finally:
        _drop_handlers(first, logger)


def test_a_moved_handler_follows_stdout_into_a_later_redirect(capsys, monkeypatch):
    """Once moved, a handler writes into a later redirect of stdout while it lasts."""
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    capsys.readouterr()
    buffer = io.StringIO()
    moved = _marker("line that moves the handler")
    inside = _marker("line inside the redirect")
    after = _marker("line after the redirect")
    try:
        logger.error(moved)
        with contextlib.redirect_stdout(buffer):
            logger.error(inside)
        logger.error(after)

        captured = capsys.readouterr()
        assert buffer.getvalue().count(inside) == 1
        assert inside not in captured.out
        assert captured.out.count(moved) == 1
        assert captured.out.count(after) == 1
    finally:
        _drop_handlers(first, logger)


def test_a_handler_never_moved_keeps_its_stream_during_a_redirect(capsys):
    """A handler whose stream never closed does not follow stdout into a redirect."""
    logger = LoggerFactory.get_logger(f"closed_stdout_probe.kept_{uuid.uuid4().hex}")
    capsys.readouterr()
    buffer = io.StringIO()
    marker = _marker("line inside the redirect")
    try:
        with contextlib.redirect_stdout(buffer):
            logger.error(marker)

        captured = capsys.readouterr()
        assert marker not in buffer.getvalue()
        assert captured.out.count(marker) == 1
    finally:
        _drop_handlers(logger)


def test_a_handler_console_to_did_not_point_writes_once_to_the_blocks_stream(
    capsys, monkeypatch
):
    """A handler on a closed stream re-added in console_to writes to its stream once.

    The handler is off its logger when console_to starts, so console_to does
    not point it anywhere: only the move off the closed stream sends its line
    to the block's stream.
    """
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    handler = _console_handler(logger)
    logger.removeHandler(handler)
    sink = io.StringIO()
    marker = _marker("line inside the block")
    capsys.readouterr()
    try:
        with LoggerFactory.console_to(sink):
            logger.addHandler(handler)
            logger.error(marker)

        captured = capsys.readouterr()
        assert sink.getvalue().count(marker) == 1
        assert marker not in captured.out
    finally:
        logger.removeHandler(handler)
        handler.close()
        _drop_handlers(first, logger)


def test_a_handler_moved_inside_console_to_writes_to_stdout_after_the_block(
    capsys, monkeypatch
):
    """A handler moved to console_to's stream goes back to stdout after the block.

    The handler is off its logger both when the block starts and when it
    ends, so console_to neither points it at its stream nor points it back.
    """
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    handler = _console_handler(logger)
    logger.removeHandler(handler)
    sink = io.StringIO()
    inside = _marker("line inside the block")
    after = _marker("line after the block")
    capsys.readouterr()
    try:
        with LoggerFactory.console_to(sink):
            logger.addHandler(handler)
            logger.error(inside)
            logger.removeHandler(handler)
        logger.addHandler(handler)
        logger.error(after)

        captured = capsys.readouterr()
        assert sink.getvalue().count(inside) == 1
        assert after not in sink.getvalue()
        assert captured.out.count(after) == 1
    finally:
        logger.removeHandler(handler)
        handler.close()
        _drop_handlers(first, logger)


def test_a_handler_made_on_a_mock_stdout_keeps_writing_to_the_mock(monkeypatch):
    """A mock standing in for stdout is not taken for a closed stream.

    A mock's ``closed`` is itself a mock, which is truthy. The record is
    logged once stdout is back to the test's own, so a handler taken off the
    mock would write there instead.
    """
    mock_stdout = MagicMock()
    first, logger = _logger_made_on(mock_stdout, monkeypatch)
    handler = _console_handler(logger)
    marker = _marker("line to the mock")
    try:
        logger.error(marker)

        assert handler.stream is mock_stdout
        written = [str(call.args[0]) for call in mock_stdout.write.call_args_list]
        assert any(marker in text for text in written)
    finally:
        _drop_handlers(first, logger)


def test_a_handler_that_found_no_stdout_moves_once_stdout_is_back(capsys, monkeypatch):
    """A handler on a closed stream stays put while stdout is None, then moves.

    The record logged while there is no stdout is lost with a logging error
    report; the next one, logged once stdout is back, reaches it.
    """
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    handler = _console_handler(logger)
    closed_stream = handler.stream
    marker = _marker("line once stdout is back")
    try:
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", None)
            logger.error("line while there is no stdout")
            assert handler.stream is closed_stream
        assert LOGGING_ERROR in capsys.readouterr().err
        logger.error(marker)

        captured = capsys.readouterr()
        assert LOGGING_ERROR not in captured.err
        assert captured.out.count(marker) == 1
    finally:
        _drop_handlers(first, logger)


def test_a_moved_handler_keeps_its_stream_while_stdout_is_none(capsys, monkeypatch):
    """A handler that follows the console stays on its stream while stdout is None."""
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    moved = _marker("line that moves the handler")
    marker = _marker("line while there is no stdout")
    try:
        logger.error(moved)
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", None)
            logger.error(marker)

        captured = capsys.readouterr()
        assert LOGGING_ERROR not in captured.err
        assert captured.out.count(moved) == 1
        assert captured.out.count(marker) == 1
    finally:
        _drop_handlers(first, logger)


def test_a_moved_handler_keeps_its_stream_while_stdout_is_closed(capsys, monkeypatch):
    """A handler that follows the console does not move onto a closed stdout."""
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    moved = _marker("line that moves the handler")
    marker = _marker("line while stdout is closed")
    closed = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    closed.close()
    try:
        logger.error(moved)
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", closed)
            logger.error(marker)

        captured = capsys.readouterr()
        assert LOGGING_ERROR not in captured.err
        assert captured.out.count(moved) == 1
        assert captured.out.count(marker) == 1
    finally:
        _drop_handlers(first, logger)


def test_a_moved_handler_keeps_its_stream_while_stdout_is_detached(capsys, monkeypatch):
    """A handler that follows the console does not move onto a detached stdout."""
    first, logger = _logger_on_a_closed_stdout(monkeypatch)
    moved = _marker("line that moves the handler")
    marker = _marker("line while stdout is detached")
    detached = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    detached.detach()
    try:
        logger.error(moved)
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", detached)
            logger.error(marker)

        captured = capsys.readouterr()
        assert LOGGING_ERROR not in captured.err
        assert captured.out.count(moved) == 1
        assert captured.out.count(marker) == 1
    finally:
        _drop_handlers(first, logger)


def test_a_logger_first_made_in_one_cli_run_leaves_no_logging_error_in_the_next():
    """A logger made inside one CLI run reports no logging error in a later run.

    Only the error report is checked: a click release that leaves a finished
    run's output open lets the line go there instead of the later run's output.
    """
    name = f"closed_stdout_probe.cli_{uuid.uuid4().hex}"
    marker = f"line from the second run {uuid.uuid4().hex}"

    @click.group()
    def cli():
        """Run one of the two commands."""

    @cli.command()
    def first():
        """Make the logger inside this run."""
        LoggerFactory.get_logger(name).error("line from the first run")

    @cli.command()
    def second():
        """Log through the logger the first run made."""
        logging.getLogger(name).error(marker)

    runner = CliRunner()
    try:
        runner.invoke(cli, ["first"])
        result = runner.invoke(cli, ["second"])

        assert LOGGING_ERROR not in result.output
    finally:
        _drop_handlers(logging.getLogger(name))


def test_a_logger_made_before_a_cli_run_still_logs_to_the_stdout_it_was_made_with(
    capsys,
):
    """A handler whose stream is still open keeps it during an in-process CLI run."""
    logger = LoggerFactory.get_logger(f"closed_stdout_probe.outer_{uuid.uuid4().hex}")
    marker = f"line from the outer logger {uuid.uuid4().hex}"

    @click.command()
    def run():
        """Log through the logger made before this run."""
        logger.error(marker)

    capsys.readouterr()
    try:
        result = CliRunner().invoke(run)

        captured = capsys.readouterr()
        assert marker not in result.output
        assert captured.out.count(marker) == 1
        assert LOGGING_ERROR not in captured.err
    finally:
        _drop_handlers(logger)


@pytest.mark.parametrize("stdout_is", ["missing", "closed"])
def test_a_record_with_no_open_stream_and_a_closed_stderr_raises_nothing(
    stdout_is, capsys, monkeypatch
):
    """A log call the console cannot take, nor stderr report, does not raise.

    The logger was made in a console_to block that ended with no usable stdout
    and a closed stderr. Its next record, once stdout is back, reaches stdout.
    """
    closed = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    closed.close()
    name = f"closed_stderr_probe.{stdout_is}_{uuid.uuid4().hex}"
    lost = _marker("line with no console at all")
    marker = _marker("line once stdout is back")
    try:
        with monkeypatch.context() as patched:
            with LoggerFactory.console_to(io.StringIO()):
                logger = LoggerFactory.get_logger(name)
                patched.setattr(
                    sys, "stdout", None if stdout_is == "missing" else closed
                )
                patched.setattr(sys, "stderr", closed)
            logger.error(lost)
        logger.error(marker)

        captured = capsys.readouterr()
        assert captured.err == ""
        assert lost not in captured.out
        assert captured.out.count(marker) == 1
    finally:
        _drop_handlers(logging.getLogger(name))


def test_a_handler_with_no_stream_moves_to_a_stderr_that_is_back(capsys, monkeypatch):
    """With stdout still None, a following handler on None writes to today's stderr.

    A console_to block ended with neither stream. The first record once
    stderr is back is written there, and the first one once stdout is back
    goes to stdout.
    """
    name = f"stderr_back_probe.{uuid.uuid4().hex}"
    on_stderr = _marker("line once stderr is back")
    on_stdout = _marker("line once stdout is back")
    try:
        with monkeypatch.context() as patched:
            with LoggerFactory.console_to(io.StringIO()):
                logger = LoggerFactory.get_logger(name)
                patched.setattr(sys, "stdout", None)
                patched.setattr(sys, "stderr", None)
            returned = io.StringIO()
            patched.setattr(sys, "stderr", returned)
            logger.error(on_stderr)
        logger.error(on_stdout)

        captured = capsys.readouterr()
        assert LOGGING_ERROR not in returned.getvalue()
        assert returned.getvalue().count(on_stderr) == 1
        assert on_stdout not in returned.getvalue()
        assert captured.err == ""
        assert captured.out.count(on_stdout) == 1
    finally:
        _drop_handlers(logging.getLogger(name))


def test_a_following_handler_leaves_a_blocks_closed_stream_for_stderr_not_stdout(
    capsys, monkeypatch
):
    """With console_to's stream closed inside the block, a line goes to stderr.

    Stdout is usable, but the block keeps it for a command's result. The
    handler is back on stdout after the block.
    """
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdout", None)
        logger = LoggerFactory.get_logger(f"closed_block_probe.{uuid.uuid4().hex}")
    inside = _marker("line inside the block")
    after = _marker("line after the block")
    sink = io.StringIO()
    capsys.readouterr()
    try:
        with LoggerFactory.console_to(sink):
            sink.close()
            logger.error(inside)
        captured = capsys.readouterr()
        assert LOGGING_ERROR not in captured.err
        assert captured.err.count(inside) == 1
        assert captured.out == ""

        logger.error(after)
        assert capsys.readouterr().out.count(after) == 1
    finally:
        _drop_handlers(logger)


def test_a_handler_whose_stderr_closed_moves_to_the_one_that_replaced_it(monkeypatch):
    """With no stdout, a handler on a stderr closed since writes to the new stderr."""
    first_stderr = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    second_stderr = io.StringIO()
    marker = _marker("line on the new stderr")
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", first_stderr)
    logger = LoggerFactory.get_logger(f"stderr_replaced_probe.{uuid.uuid4().hex}")
    try:
        assert _console_handler(logger).stream is first_stderr
        first_stderr.close()
        monkeypatch.setattr(sys, "stderr", second_stderr)

        logger.error(marker)

        assert LOGGING_ERROR not in second_stderr.getvalue()
        assert second_stderr.getvalue().count(marker) == 1
    finally:
        _drop_handlers(logger)


@pytest.mark.parametrize(
    "encoding, errors, shown",
    [
        # U+FFFD stands for a byte of a tool's output that is not UTF-8
        ("latin-1", "strict", "caf\xe9 \\ufffd end"),
        ("ascii", "strict", "caf\\xe9 \\ufffd end"),
        ("utf-8", "strict", "caf\xe9 \ufffd end"),
        # A stream with an error handler of its own keeps it
        ("ascii", "replace", "caf? ? end"),
    ],
)
def test_a_line_its_stream_cannot_encode_is_printed_with_escapes(
    capsys, monkeypatch, encoding, errors, shown
):
    """The characters the encoding lacks are escaped; the others stay."""
    written = io.BytesIO()
    stream = io.TextIOWrapper(written, encoding=encoding, errors=errors)
    first, logger = _logger_made_on(stream, monkeypatch)
    try:
        logger.error("caf\xe9 \ufffd end")

        assert shown in written.getvalue().decode(encoding)
        assert LOGGING_ERROR not in capsys.readouterr().err
    finally:
        _drop_handlers(first, logger)


def test_a_lone_surrogate_is_printed_as_its_escape(capsys, monkeypatch):
    """Python reads a file name's odd byte as one, which UTF-8 cannot encode."""
    written = io.BytesIO()
    stream = io.TextIOWrapper(written, encoding="utf-8")
    first, logger = _logger_made_on(stream, monkeypatch)
    try:
        logger.error("name \udcff end")

        assert b"name \\udcff end" in written.getvalue()
        assert LOGGING_ERROR not in capsys.readouterr().err
    finally:
        _drop_handlers(first, logger)

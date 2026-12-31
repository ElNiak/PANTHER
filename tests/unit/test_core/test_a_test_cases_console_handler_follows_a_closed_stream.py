"""A test case's own console handler keeps logging once its stream closes.

Each test case gives its logger, named after the test, a console handler made
on the ``sys.stderr`` of the moment the test case is built. That can be a
stream that closes later: an in-process CLI run's error output, or a test's
capture. Its records after that go to the current console stream, with no
"Logging error" report, as the logger factory's console handlers do, except
that the console stream is stderr: the stream ``LoggerFactory.console_to``
was given while that block runs, or else ``sys.stderr``. A handler moved this
way follows the console stream from then on. A handler whose stream stays open
keeps writing there, and the handler stays the test case's own: the factory
does not take it for one of the handlers it made.
"""

import contextlib
import io
import logging
import sys
import uuid

import pytest

from panther.config.core.components.builders import GlobalConfigBuilder
from panther.config.core.models import experiment as experiment_models
from panther.core.test_cases.base import test_case_base
from panther.core.utils.logger_factory import LoggerFactory

LOGGING_ERROR = "--- Logging error ---"


class _IdleCase(test_case_base.TestCaseBase):
    """A test case that runs nothing."""

    def run(self):
        """Run nothing."""

    def deploy_services(self):
        """Deploy nothing."""

    def execute_steps(self):
        """Execute nothing."""

    def validate_assertions(self):
        """Validate nothing."""


def _marker(text):
    """Return ``text`` with a suffix no other line in the run holds."""
    return f"{text} {uuid.uuid4().hex}"


def _console_handler(case):
    """Return the one handler of the case's logger that writes to a stream."""
    (handler,) = [
        handler
        for handler in case.logger.handlers
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
    ]
    return handler


@pytest.fixture
def build_case(tmp_path):
    """Build test cases, closing their loggers' handlers afterwards.

    Each case names two loggers: its own, after the test name, which holds
    the console handler, and ``ITestCase``'s ``<class name>.<test name>``.
    """
    built = []
    global_config = GlobalConfigBuilder().build(
        {
            "logging": {"enable_colors": False},
            "progress": {"enable_progress_bar": False, "show_test_status": False},
        },
        resolve_env=False,
    )

    def build():
        test_config = experiment_models.TestConfig(
            name=f"console_probe_{uuid.uuid4().hex}",
            network_environment={"type": "docker_compose"},
            services={
                "server": {
                    "name": "server",
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                }
            },
        )
        case = _IdleCase(test_config, global_config, None, tmp_path)
        built.append(case)
        return case

    yield build
    for case in built:
        class_logger = logging.getLogger(
            f"{type(case).__name__}.{case.test_config.name}"
        )
        for logger in (case.logger, class_logger):
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


def _case_built_on(stream, build_case, monkeypatch):
    """Return a test case built while ``sys.stderr`` was ``stream``.

    Stderr is back to the test's own when this returns.
    """
    with monkeypatch.context() as patched:
        patched.setattr(sys, "stderr", stream)
        return build_case()


def _case_on_a_closed_stderr(build_case, monkeypatch):
    """Return a test case built while stderr was a stream that is closed now.

    That stream is a text wrapper over bytes, as an in-process CLI run's
    error output is: once closed, both writing and flushing it raise.
    """
    gone = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    case = _case_built_on(gone, build_case, monkeypatch)
    gone.close()
    return case


def test_a_case_whose_stderr_was_closed_logs_on_the_current_stderr(
    build_case, capsys, monkeypatch
):
    """A case built while stderr was a stream closed since logs on today's stderr."""
    case = _case_on_a_closed_stderr(build_case, monkeypatch)
    capsys.readouterr()
    marker = _marker("line after the stderr closed")

    case.logger.error(marker)

    captured = capsys.readouterr()
    assert LOGGING_ERROR not in captured.err
    assert captured.err.count(marker) == 1
    assert marker not in captured.out


def test_a_case_whose_stderr_was_detached_logs_on_the_current_stderr(
    build_case, capsys, monkeypatch
):
    """A stream whose ``closed`` raises counts as closed, and logging raises nothing."""
    gone = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    case = _case_built_on(gone, build_case, monkeypatch)
    gone.detach()
    capsys.readouterr()
    marker = _marker("line after the stderr was detached")

    case.logger.error(marker)

    captured = capsys.readouterr()
    assert LOGGING_ERROR not in captured.err
    assert captured.err.count(marker) == 1


def test_flushing_a_cases_handler_whose_stderr_was_closed_raises_nothing(
    build_case, monkeypatch
):
    """The console handler on a closed stream skips the flush instead of raising."""
    case = _case_on_a_closed_stderr(build_case, monkeypatch)

    _console_handler(case).flush()


def test_a_moved_handler_follows_stderr_into_a_later_redirect(
    build_case, capsys, monkeypatch
):
    """Once moved, the handler writes into a later redirect of stderr while it lasts."""
    case = _case_on_a_closed_stderr(build_case, monkeypatch)
    capsys.readouterr()
    buffer = io.StringIO()
    moved = _marker("line that moves the handler")
    inside = _marker("line inside the redirect")
    after = _marker("line after the redirect")

    case.logger.error(moved)
    with contextlib.redirect_stderr(buffer):
        case.logger.error(inside)
    case.logger.error(after)

    captured = capsys.readouterr()
    assert LOGGING_ERROR not in buffer.getvalue()
    assert LOGGING_ERROR not in captured.err
    assert buffer.getvalue().count(inside) == 1
    assert after not in buffer.getvalue()
    assert inside not in captured.err
    assert captured.err.count(moved) == 1
    assert captured.err.count(after) == 1


def test_a_moved_handler_writes_to_console_tos_stream_in_the_block(
    build_case, capsys, monkeypatch
):
    """A moved handler does not leave the stream console_to gave, while it runs."""
    case = _case_on_a_closed_stderr(build_case, monkeypatch)
    sink = io.StringIO()
    moved = _marker("line that moves the handler")
    inside = _marker("line inside the block")

    case.logger.error(moved)
    capsys.readouterr()
    with LoggerFactory.console_to(sink):
        case.logger.error(inside)

    captured = capsys.readouterr()
    assert sink.getvalue().count(inside) == 1
    assert inside not in captured.err
    assert LOGGING_ERROR not in captured.err


def test_a_cases_console_handler_writes_to_stderr(build_case, capsys):
    """The handler writes a case's records to stderr, not to stdout."""
    case = build_case()
    capsys.readouterr()
    marker = _marker("line on the console")

    case.logger.error(marker)

    captured = capsys.readouterr()
    assert captured.err.count(marker) == 1
    assert marker not in captured.out


def test_a_handler_never_moved_keeps_its_stream_during_a_redirect(build_case, capsys):
    """A handler whose stream never closed does not follow stderr into a redirect."""
    case = build_case()
    capsys.readouterr()
    buffer = io.StringIO()
    marker = _marker("line inside the redirect")

    with contextlib.redirect_stderr(buffer):
        case.logger.error(marker)

    captured = capsys.readouterr()
    assert marker not in buffer.getvalue()
    assert captured.err.count(marker) == 1


def test_a_cases_console_handler_stays_the_cases_own(build_case):
    """The factory does not take the handler for one of its own; it keeps its level."""
    case = build_case()

    handler = _console_handler(case)

    assert not getattr(handler, "_panther_factory", False)
    assert handler.level == case.log_level


def test_a_cases_record_raises_nothing_when_every_stderr_is_closed(
    build_case, monkeypatch
):
    """A record whose stream and whose report's stderr are both closed is dropped."""
    case = _case_on_a_closed_stderr(build_case, monkeypatch)
    also_closed = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    also_closed.close()
    monkeypatch.setattr(sys, "stderr", also_closed)

    case.logger.error("line with no stderr to write to")

    assert _console_handler(case).stream is not also_closed


def test_a_test_cases_line_its_stream_cannot_encode_is_printed(
    build_case, capsys, monkeypatch
):
    """The character stderr's encoding lacks is written as its escape."""
    written = io.BytesIO()
    stream = io.TextIOWrapper(written, encoding="latin-1")
    case = _case_built_on(stream, build_case, monkeypatch)

    case.logger.error("caf\xe9 \ufffd end")

    assert "caf\xe9 \\ufffd end" in written.getvalue().decode("latin-1")
    assert "--- Logging error ---" not in capsys.readouterr().err

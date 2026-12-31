"""PANTHER's log files hold no color codes, and a console holds them on a terminal.

With ``enable_colors`` a console handler colors its lines while the stream it
writes to is a terminal. A pipe or a redirected file gets plain lines, unless
``FORCE_COLOR`` asks for colors there; ``NO_COLOR`` turns them off everywhere.
A log file is plain whatever these say: a run's experiment.log, a test's
test.log and an observer's own log file.
"""

import io
import logging
import os
import subprocess
import sys
import uuid

import pytest
from colorlog import ColoredFormatter

from panther.config.core.components.builders import GlobalConfigBuilder
from panther.config.core.models import experiment as experiment_models
from panther.core.observer.impl.logger_observer import LoggerObserver
from panther.core.test_cases.base import test_case_base
from panther.core.utils import logger_factory
from panther.core.utils.logger_factory import LoggerFactory

ESCAPE = "\x1b"
LINE_FORMAT = "%(asctime)s [%(levelname)s] - %(module)s - %(message)s"


class _Terminal(io.StringIO):
    """A stream that says it is a terminal."""

    def isatty(self):
        """Say yes."""
        return True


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


def _drop_handlers(logger):
    """Remove and close every handler of ``logger``."""
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


@pytest.fixture(autouse=True)
def terminal_environment(monkeypatch):
    """Take the outer environment's word on colors away."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")


@pytest.fixture
def colored_factory():
    """Give the factory colors and a known format, and its own back afterwards.

    An earlier test may have left it with others. A plain formatter shows the
    format, a colored one a changed copy of it.
    """
    first = LoggerFactory.get_logger(f"plain_files_probe.{uuid.uuid4().hex}")
    colors = isinstance(first.handlers[0].formatter, ColoredFormatter)
    LoggerFactory.initialize({"enable_colors": False})
    second = LoggerFactory.get_logger(f"plain_files_probe.{uuid.uuid4().hex}")
    line_format = second.handlers[0].formatter._fmt
    LoggerFactory.initialize({"enable_colors": True, "format": LINE_FORMAT})
    yield
    LoggerFactory.initialize({"enable_colors": colors, "format": line_format})
    _drop_handlers(first)
    _drop_handlers(second)


@pytest.fixture
def logger_on(colored_factory, monkeypatch, tmp_path):
    """Make colored factory loggers that write to a stream and to run.log."""
    made = []
    LoggerFactory.initialize(
        {"enable_colors": True, "output_file": str(tmp_path / "run.log")}
    )

    def make(stream):
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdout", stream)
            made.append(
                LoggerFactory.get_logger(f"plain_files_probe.{uuid.uuid4().hex}")
            )
        return made[-1]

    yield make
    LoggerFactory.release_output_file(tmp_path / "run.log")
    for logger in made:
        _drop_handlers(logger)


@pytest.fixture
def case_on(monkeypatch, tmp_path):
    """Build test cases with colors on whose console is a given stream."""
    built = []
    global_config = GlobalConfigBuilder().build(
        {
            "logging": {"enable_colors": True},
            "progress": {"enable_progress_bar": False, "show_test_status": False},
        },
        resolve_env=False,
    )

    def build(stream):
        test_config = experiment_models.TestConfig(
            name=f"plain_files_{uuid.uuid4().hex}",
            network_environment={"type": "docker_compose"},
            services={
                "server": {
                    "name": "server",
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                }
            },
        )
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stderr", stream)
            built.append(_IdleCase(test_config, global_config, None, tmp_path))
        return built[-1]

    yield build
    for case in built:
        _drop_handlers(case.logger)
        _drop_handlers(
            logging.getLogger(f"{type(case).__name__}.{case.test_config.name}")
        )


def test_a_logger_colors_its_terminal_and_not_its_file(logger_on, tmp_path):
    """One record gives a colored line on the terminal and a plain one in the file."""
    terminal = _Terminal()
    logger = logger_on(terminal)

    logger.error("the line")

    shown = terminal.getvalue()
    assert ESCAPE in shown and "the line" in shown
    written = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert "[ERROR] - " in written and written.endswith("the line\n")
    assert ESCAPE not in written


def test_forced_colors_do_not_reach_the_file(logger_on, monkeypatch, tmp_path):
    """FORCE_COLOR is for the console: the log file stays plain."""
    monkeypatch.setenv("FORCE_COLOR", "1")
    piped = io.StringIO()

    logger_on(piped).error("the line")

    assert ESCAPE in piped.getvalue()
    assert ESCAPE not in (tmp_path / "run.log").read_text(encoding="utf-8")


def test_a_traceback_the_console_colors_is_plain_in_the_file(
    logger_on, monkeypatch, tmp_path
):
    """A colored traceback is not left on the record for the file to write.

    A formatter keeps a traceback's text on the record. colorlog colors that
    text where Python can, from 3.13 on; the stand-in does so on every version.
    """
    terminal = _Terminal()
    logger = logger_on(terminal)
    (console,) = [
        handler
        for handler in logger.handlers
        if not isinstance(handler, logging.FileHandler)
    ]
    monkeypatch.setattr(
        console.formatter,
        "formatException",
        lambda exc_info: f"{ESCAPE}[35mTraceback of {exc_info[1]}{ESCAPE}[0m",
    )

    try:
        raise ValueError("the cause")
    except ValueError:
        logger.exception("the line")

    assert f"{ESCAPE}[35mTraceback of the cause" in terminal.getvalue()
    written = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert "ValueError: the cause" in written
    assert ESCAPE not in written


@pytest.mark.parametrize(
    "is_terminal, environment, colored",
    [
        (True, {}, True),
        (False, {}, False),
        (False, {"FORCE_COLOR": "1"}, True),
        (False, {"FORCE_COLOR": ""}, False),
        (True, {"NO_COLOR": "1"}, False),
        (False, {"NO_COLOR": "1", "FORCE_COLOR": "1"}, False),
        (True, {"TERM": "dumb"}, False),
        (True, {"TERM": "dumb", "FORCE_COLOR": "1"}, True),
    ],
    ids=lambda value: str(value),
)
def test_a_console_line_has_colors_when_its_stream_shows_them(
    logger_on, case_on, monkeypatch, is_terminal, environment, colored
):
    """The factory's console handler and a test case's decide alike."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    for make in (logger_on, lambda stream: case_on(stream).logger):
        stream = _Terminal() if is_terminal else io.StringIO()

        make(stream).error("the line")

        assert "the line" in stream.getvalue()
        assert (ESCAPE in stream.getvalue()) is colored


@pytest.mark.parametrize("environment", [{}, {"FORCE_COLOR": "1"}], ids=str)
def test_a_programs_piped_output_has_colors_only_when_forced(tmp_path, environment):
    """The root logger's console too: a program's own ``logging.error`` calls."""
    program = """
import logging
from panther.core.utils.logger_factory import LoggerFactory
LoggerFactory.initialize({"enable_colors": True, "output_file": "run.log"})
logging.error("the root's line")
logging.getLogger("a_programs_own").error("its line")
"""

    done = subprocess.run(
        [sys.executable, "-c", program],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), **environment},
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )

    written = (tmp_path / "run.log").read_text(encoding="utf-8")
    for line in ("the root's line", "its line"):
        assert f"{line}\n" in written
        (shown,) = [shown for shown in done.stdout.splitlines() if line in shown]
        assert (ESCAPE in shown) is bool(environment)
    assert ESCAPE not in written


def test_a_handler_looks_at_the_stream_each_record_goes_to(logger_on):
    """A handler that moves off its terminal and back drops its colors meanwhile."""
    terminal, piped = _Terminal(), io.StringIO()
    logger = logger_on(terminal)

    with LoggerFactory.console_to(piped):
        logger.error("the redirected line")
    logger.error("the line")

    assert "the redirected line" in piped.getvalue()
    assert ESCAPE not in piped.getvalue()
    assert ESCAPE in terminal.getvalue()


def test_a_test_cases_log_is_plain_beside_a_colored_console(case_on):
    """test.log has the console's line without its codes."""
    terminal = _Terminal()
    case = case_on(terminal)

    case.logger.error("the line")

    assert ESCAPE in terminal.getvalue()
    written = (case.test_experiment_dir / "test.log").read_text(encoding="utf-8")
    assert "the line\n" in written
    assert ESCAPE not in written


def test_an_observers_log_files_are_plain(colored_factory, monkeypatch, tmp_path):
    """The event log and the log file made on its first line hold no codes."""
    monkeypatch.setenv("FORCE_COLOR", "1")
    observer = LoggerObserver(
        output_file=str(tmp_path / "events.log"), enable_colors=True
    )
    lazy = observer._add_lazy_file_handler(observer.logger, tmp_path / "lazy.log")
    try:
        observer.logger.error("the line")
    finally:
        observer.logger.removeHandler(lazy)
        lazy.close()
        observer.close()
        _drop_handlers(observer.logger)

    for name in ("events.log", "lazy.log"):
        written = (tmp_path / name).read_text(encoding="utf-8")
        assert written.endswith("the line\n")
        assert ESCAPE not in written


def test_a_stream_that_cannot_answer_shows_no_colors(monkeypatch):
    """A closed or detached stream, or one without ``isatty``, is no terminal."""
    closed = io.TextIOWrapper(io.BytesIO())
    closed.close()
    detached = io.TextIOWrapper(io.BytesIO())
    detached.detach()

    for stream in (closed, detached, object()):
        assert logger_factory.is_terminal_capable(stream) is False

    monkeypatch.setattr(sys, "stdout", _Terminal())
    assert logger_factory.is_terminal_capable() is True
    monkeypatch.setattr(sys, "stdout", None)
    assert logger_factory.is_terminal_capable() is False

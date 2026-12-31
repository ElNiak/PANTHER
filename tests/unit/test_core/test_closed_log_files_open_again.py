"""``LoggerFactory.close_log_files`` closes log files that the next line reopens.

An experiment has one log file per test and a handler on its own log for each
logger, and none of them needs to stay open between two tests. Only a handler
that appends is closed: one that opens its file with ``w`` would lose what the
file holds, or not open it again.
"""

import logging
import threading

import pytest

from panther.core.utils.logger_factory import LoggerFactory


@pytest.fixture
def add_handler():
    """Return a function that gives a new logger a file handler."""
    added = []

    def add(path, mode="a", handler_class=logging.FileHandler):
        logger = logging.Logger(f"closed_log_files.{path.name}.{len(added)}")
        logging.root.manager.loggerDict[logger.name] = logger
        handler = handler_class(path, mode=mode)
        logger.addHandler(handler)
        added.append((logger, handler))
        return logger, handler

    yield add
    for logger, handler in added:
        logger.removeHandler(handler)
        handler.close()
        del logging.root.manager.loggerDict[logger.name]


def test_the_next_line_reaches_the_closed_file(tmp_path, add_handler):
    logger, handler = add_handler(tmp_path / "test.log")
    logger.warning("before")

    LoggerFactory.close_log_files(tmp_path)

    assert handler.stream is None
    assert handler in logger.handlers
    logger.warning("after")
    assert (tmp_path / "test.log").read_text() == "before\nafter\n"


def test_a_file_outside_the_folder_stays_open(tmp_path, add_handler):
    """A sibling folder whose name only starts the same is outside too."""
    (tmp_path / "run").mkdir()
    (tmp_path / "run2").mkdir()
    _, inside = add_handler(tmp_path / "run" / "a.log")
    _, sibling = add_handler(tmp_path / "run2" / "b.log")

    LoggerFactory.close_log_files(tmp_path / "run")

    assert inside.stream is None
    assert sibling.stream is not None


def test_a_file_that_is_not_appended_to_stays_open(tmp_path, add_handler):
    logger, handler = add_handler(tmp_path / "once.log", mode="w")
    logger.warning("before")

    LoggerFactory.close_log_files(tmp_path)

    assert handler.stream is not None
    logger.warning("after")
    assert (tmp_path / "once.log").read_text() == "before\nafter\n"


def test_a_handler_of_the_root_logger_is_closed_too(tmp_path):
    handler = logging.FileHandler(tmp_path / "root.log")
    logging.root.addHandler(handler)
    try:
        LoggerFactory.close_log_files(tmp_path)
        assert handler.stream is None
    finally:
        logging.root.removeHandler(handler)
        handler.close()


def test_a_file_that_cannot_be_flushed_ends_nothing(tmp_path, add_handler):
    """A full disk at the end of a test leaves the other files closed."""

    class FullDisk(logging.FileHandler):
        def flush(self):
            raise OSError(28, "No space left on device")

    _, full = add_handler(tmp_path / "a.log", handler_class=FullDisk)
    _, other = add_handler(tmp_path / "b.log")

    LoggerFactory.close_log_files(tmp_path)

    assert full.stream is None
    assert other.stream is None


def test_a_line_written_while_the_files_are_closed_is_kept(tmp_path, add_handler):
    logger, _ = add_handler(tmp_path / "busy.log")
    lines = 3000

    def write():
        for number in range(lines):
            logger.warning("line %d.", number)

    writer = threading.Thread(target=write)
    writer.start()
    while writer.is_alive():
        LoggerFactory.close_log_files(tmp_path)
    writer.join()

    written = (tmp_path / "busy.log").read_text().splitlines()
    assert written == [f"line {number}." for number in range(lines)]

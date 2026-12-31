"""The shipped Docker user mapping example loads with no 'Unknown field' warning.

A top-level section no config model declares sets nothing, and every load names
it in one warning on the 'panther.config' logger. Users copy this example, so
each section it shows is one PANTHER declares. It is loaded through
``load_full_config``, as ``panther run`` loads it.
"""

import logging
from pathlib import Path

import pytest

from panther.config import ConfigurationManager

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "experiment-config"
    / "examples"
    / "network_environment"
    / "docker"
    / "docker_user_mapping_example.yaml"
)


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """Load with a HOME of its own and a DOCKER_HOST nothing listens on."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def unknown_field_lines():
    """Return a function that lists the 'Unknown field' lines logged so far.

    PANTHER's logging setup can turn the logger's propagation off, so the lines
    are read from a handler of its own; the logger's level and disabled flag are
    put back afterwards.
    """
    logger = logging.getLogger("panther.config")
    collector = _LineCollector()
    saved_level, saved_disabled = logger.level, logger.disabled
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    logger.addHandler(collector)
    try:
        yield lambda: [
            line for line in collector.lines if line.startswith("Unknown field")
        ]
    finally:
        logger.removeHandler(collector)
        logger.setLevel(saved_level)
        logger.disabled = saved_disabled


def test_the_example_logs_no_unknown_field(unknown_field_lines):
    """Loading the example logs no 'Unknown field' line."""
    _, experiment = ConfigurationManager().load_full_config(str(EXAMPLE))

    assert experiment.tests
    assert unknown_field_lines() == []


def test_an_undeclared_section_in_a_copy_of_the_example_is_warned(
    unknown_field_lines, tmp_path
):
    """The check above reads the line a load logs for a stray section."""
    copy = tmp_path / EXAMPLE.name
    copy.write_text(
        EXAMPLE.read_text(encoding="utf-8") + "\nstray_section:\n  a_switch: true\n",
        encoding="utf-8",
    )

    ConfigurationManager().load_full_config(str(copy))

    (line,) = [line for line in unknown_field_lines() if "'stray_section'" in line]
    assert line.startswith("Unknown field(s) in experiment config: [")

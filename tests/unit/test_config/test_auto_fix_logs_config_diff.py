"""The experiment builder's auto-fix logs what it changed, not a second summary.

``ExperimentBuilder._apply_auto_fixes`` logs the incoming config's summary, then
puts an empty ``tests`` list where the config has none. At DEBUG it then logs
``Auto-fix: <diff>``, the difference between the config before and after the
fix, where it once logged a second full "Tests after fix" summary. The config is
loaded through ``load_full_config``, as ``panther run`` loads it.
"""

import logging
from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.core.utils.config_summarizer import ConfigSummarizer
from panther.core.utils.logger_factory import LoggerFactory

BUILDER_LOGGER = "panther.config.core.components.builders.ExperimentBuilder"
MINIMAL_CONFIG = (
    Path(__file__).resolve().parents[3]
    / "experiment-config"
    / "base"
    / "experiment_config_example_minimal.yaml"
)


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def builder_lines():
    """Return the list of the lines the experiment builder's logger emits.

    The factory configures the builder's logger first, since its first
    configuration clears the handlers a test attached before it.
    """
    logger = LoggerFactory.get_logger(BUILDER_LOGGER)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _LineCollector()
    logger.addHandler(collector)
    yield collector.lines
    logger.removeHandler(collector)
    logger.setLevel(level)


def _auto_fix_lines(lines):
    return [line for line in lines if line.startswith(("Auto-fix", "Tests after"))]


def _write(tmp_path, data):
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(data))
    return str(path)


FIXED_CASES = [
    pytest.param(
        {"logging": {"level": "INFO"}},
        "Auto-fix: Config changes: Config: tests(added=[])",
        id="no_tests_key",
    ),
    pytest.param(
        {"tests": None},
        "Auto-fix: Config changes: Config: tests(old=None, new=[])",
        id="null_tests",
    ),
]


@pytest.mark.parametrize("data, expected", FIXED_CASES)
def test_a_fixed_config_logs_the_change(builder_lines, tmp_path, data, expected):
    """A config without tests logs the added list, then fails to build."""
    with pytest.raises(ValueError, match="At least one test"):
        ConfigurationManager().load_full_config(_write(tmp_path, data))

    assert [line for line in builder_lines if line.startswith("Initial config")]
    assert _auto_fix_lines(builder_lines) == [expected]


def test_a_config_that_needs_no_fix_logs_no_change(builder_lines):
    """The shipped minimal config builds and logs that nothing changed."""
    _, experiment = ConfigurationManager().load_full_config(str(MINIMAL_CONFIG))

    assert experiment.tests
    assert _auto_fix_lines(builder_lines) == ["Auto-fix: No configuration changes"]


def _self_referring_config(tmp_path):
    path = tmp_path / "experiment.yaml"
    path.write_text(MINIMAL_CONFIG.read_text() + "\nextra_recursive: &a [1, *a]\n")
    return str(path)


def test_a_config_that_refers_to_itself_builds_and_says_the_diff_was_not_computed(
    builder_lines, tmp_path
):
    """A YAML alias that refers to itself builds, as it did before the diff."""
    _, experiment = ConfigurationManager().load_full_config(
        _self_referring_config(tmp_path)
    )

    assert experiment.tests
    assert _auto_fix_lines(builder_lines) == [
        "Auto-fix: not computed (the configuration refers to itself)"
    ]


def test_a_builder_logger_above_debug_skips_the_diff(monkeypatch, tmp_path):
    """A builder logger set above DEBUG neither compares nor logs the diff.

    LoggerFactory keeps the loggers it configures at DEBUG and filters in their
    handlers, so in a run the diff is still computed; this pins the skip for a
    logger whose own level is raised.
    """
    calls = []
    real_diff = ConfigSummarizer.diff_configs

    def counting_diff(*args, **kwargs):
        calls.append(args)
        return real_diff(*args, **kwargs)

    monkeypatch.setattr(ConfigSummarizer, "diff_configs", counting_diff)
    logger = LoggerFactory.get_logger(BUILDER_LOGGER)
    level = logger.level
    logger.setLevel(logging.INFO)
    try:
        _, experiment = ConfigurationManager().load_full_config(
            _self_referring_config(tmp_path)
        )
    finally:
        logger.setLevel(level)

    assert experiment.tests
    assert calls == []

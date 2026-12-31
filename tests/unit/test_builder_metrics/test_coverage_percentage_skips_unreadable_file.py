"""The pytest metrics plugin skips a coverage file it cannot read, and nothing else.

At session end the plugin looks for a coverage report under the working
directory and records its percentage. A candidate file that cannot be opened
(an ``OSError``) is skipped for the next one; any other failure while reading
it is a bug and reaches the caller. ``record`` and ``flush`` are replaced by
recorders, so no metrics store is written.
"""

import time

import pytest

from panther.builder_metrics import pytest_plugin

COVERAGE_XML = (
    '<?xml version="1.0" ?>\n'
    '<coverage line-rate="0.5">'
    '<packages><package name="panther" line-rate="0.75"/></packages>'
    "</coverage>\n"
)


@pytest.fixture
def recorded(monkeypatch, tmp_path):
    """Run in an empty working directory and keep what the plugin records."""
    monkeypatch.chdir(tmp_path)
    metrics = {}
    monkeypatch.setattr(
        pytest_plugin,
        "record",
        lambda name, value, tags=None: metrics.update({name: value}),
    )
    monkeypatch.setattr(pytest_plugin, "flush", lambda kind, extra=None: "run-id")
    return metrics


def finish_session():
    """Run the plugin's session-end hook as pytest would after a session."""
    plugin = pytest_plugin.PantherMetricsPlugin()
    plugin.session_start_time = time.perf_counter()
    plugin.pytest_sessionfinish(session=None)


def test_an_unreadable_coverage_file_is_skipped_for_the_next_one(recorded, tmp_path):
    # A directory named coverage.xml exists but cannot be opened as a file.
    (tmp_path / "coverage.xml").mkdir()
    (tmp_path / "htmlcov").mkdir()
    (tmp_path / "htmlcov" / "coverage.xml").write_text(COVERAGE_XML)

    finish_session()

    assert recorded["pytest.coverage_pct"] == pytest.approx(75.0)


def test_another_failure_reading_a_coverage_file_reaches_the_caller(
    recorded, tmp_path, monkeypatch
):
    (tmp_path / "coverage.xml").write_text(COVERAGE_XML)

    def broken_parse(source):
        raise RuntimeError("parser broke")

    monkeypatch.setattr(pytest_plugin.ET, "parse", broken_parse)

    with pytest.raises(RuntimeError, match="parser broke"):
        finish_session()
    assert "pytest.coverage_pct" not in recorded

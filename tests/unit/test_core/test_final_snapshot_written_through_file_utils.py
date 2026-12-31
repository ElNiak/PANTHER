"""The final log statistics snapshot is written through ``FileUtils.write_json_file``.

``ExperimentAnalysisMixin`` saves ``log_statistics_<experiment>_final_snapshot.json``
with ``LogStatisticsReporter.save_real_time_snapshot``. The snapshot goes through
the shared JSON writer: two-space indents, datetimes written as strings, and
text kept as UTF-8 rather than escaped. These tests call the reporter directly,
fed by a real ``LogStatisticsHandler``, because a run reaches the snapshot only
when log statistics are switched on in the configuration.
"""

import json
import logging
from datetime import datetime

import pytest

from panther.core.utils.file_utils import FileOperationError, FileUtils
from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_handler import LogStatisticsHandler
from panther.core.utils.log_statistics_reporter import LogStatisticsReporter

MODULE = "réseau_probe"


@pytest.fixture
def reporter():
    """A reporter over a collector that a statistics handler has fed one record."""
    collector = LogStatisticsCollector(track_performance=False)
    handler = LogStatisticsHandler(collector)
    record = logging.LogRecord(
        name="panther.plugins.probe",
        level=logging.INFO,
        pathname=f"/srv/panther/plugins/{MODULE}.py",
        lineno=1,
        msg="probe started",
        args=(),
        exc_info=None,
    )
    try:
        handler.handle(record)
        yield LogStatisticsReporter(collector)
    finally:
        handler.close()


def test_the_final_snapshot_keeps_text_as_utf8(reporter, tmp_path, monkeypatch):
    path = tmp_path / "log_statistics" / "log_statistics_exp_final_snapshot.json"
    written = []
    write_json_file = FileUtils.write_json_file

    def counting_write_json_file(file_path, *args, **kwargs):
        written.append(file_path)
        return write_json_file(file_path, *args, **kwargs)

    monkeypatch.setattr(
        FileUtils, "write_json_file", staticmethod(counting_write_json_file)
    )

    assert reporter.save_real_time_snapshot(path) is True

    assert written == [path]

    text = path.read_text(encoding="utf-8")
    assert MODULE in text
    assert "\\u00e9" not in text
    snapshot = json.loads(text)
    assert snapshot["message_distribution"]["by_module"] == {MODULE: 1}
    assert isinstance(snapshot["timestamp"], str)
    assert datetime.fromisoformat(snapshot["session_info"]["start_time"])
    assert text.splitlines()[1].startswith('  "')
    assert not text.splitlines()[1].startswith("   ")


def test_a_snapshot_that_cannot_be_written_reports_and_returns_false(
    reporter, tmp_path, capsys
):
    blocker = tmp_path / "log_statistics"
    blocker.write_text("not a directory", encoding="utf-8")
    path = blocker / "log_statistics_exp_final_snapshot.json"

    assert reporter.save_real_time_snapshot(path) is False

    out = capsys.readouterr().out
    assert f"Error saving real-time snapshot to {path}" in out
    assert "Failed to write JSON file" in out
    assert blocker.read_text(encoding="utf-8") == "not a directory"


def test_write_json_file_serialises_through_the_given_default(tmp_path):
    path = tmp_path / "out.json"
    when = datetime(2020, 1, 2, 3, 4, 5)

    FileUtils.write_json_file(path, {"when": when}, default=str)

    assert json.loads(path.read_text(encoding="utf-8")) == {"when": str(when)}


def test_write_json_file_without_a_default_refuses_a_datetime(tmp_path):
    path = tmp_path / "out.json"

    with pytest.raises(FileOperationError, match="out.json"):
        FileUtils.write_json_file(path, {"when": datetime(2020, 1, 2)})

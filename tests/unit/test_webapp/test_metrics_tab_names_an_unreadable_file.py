"""The Metrics tab names a metrics.json it cannot read, and says why.

Such a run collected metrics, so the advice to run with ``--enable-metrics``
would be wrong for it: only a run without the file gets that advice. The tab asks
the web app's own results service for a run on disk. NiceGUI's ``ui`` is stubbed.
"""

import importlib
import os
import sys
from unittest.mock import MagicMock

import pytest

from panther.core.metrics import data_loader
from panther.webapp.services.results import ResultsService

# The package re-exports the metrics_panel function under the module's name,
# so the module itself is fetched by its dotted path.
panel_module = importlib.import_module(
    "panther.webapp.components.display.metrics_panel"
)

GOOD = '{"timing_metrics": {"setup": 2.5}}'

needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="a mode-000 file stays readable to root, and needs POSIX modes",
)


@pytest.fixture
def metrics_file(tmp_path):
    """Return the path of a run's metrics.json, in a folder that exists.

    Args:
        tmp_path: pytest's temporary folder.

    Returns:
        The path, where no file is yet.
    """
    folder = tmp_path / "2026-01-15_10-00-00_run" / "metrics"
    folder.mkdir(parents=True)
    return folder / "metrics.json"


@pytest.fixture
def open_tab(metrics_file, monkeypatch):
    """Open the run's Metrics tab, again and again with one service.

    Args:
        metrics_file: The path of the run's metrics.json.
        monkeypatch: pytest's monkeypatch fixture.

    Returns:
        A function that renders the tab and returns the texts of its labels.
    """
    monkeypatch.setattr(panel_module, "stat_card", MagicMock())
    run = metrics_file.parent.parent
    service = ResultsService(str(run.parent))

    def render():
        ui = MagicMock()
        monkeypatch.setattr(panel_module, "ui", ui)
        panel_module.metrics_panel(service, str(run))
        return [call.args[0] for call in ui.label.call_args_list]

    return render


@pytest.fixture
def warnings(monkeypatch, caplog):
    """Collect what the loader logs, wherever PANTHER's logging sends it.

    Args:
        monkeypatch: pytest's monkeypatch fixture.
        caplog: pytest's caplog fixture.

    Returns:
        A function that returns the messages logged so far.
    """
    monkeypatch.setattr(data_loader.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(data_loader.logger, "propagate", False)
    return lambda: [record.getMessage() for record in caplog.records]


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        pytest.param(b'{"summary": {', "line 1 column 14", id="cut-short"),
        pytest.param(b"", "line 1 column 1", id="empty"),
        pytest.param(b"\xef\xbb\xbf{}", "BOM", id="byte-order-mark"),
        pytest.param(b"[1, 2]", "top level is not a JSON object", id="no-object"),
        pytest.param(GOOD.encode("utf-16"), "'utf-8' codec", id="not-utf-8"),
        pytest.param(b"[" * 200_000, "recursion", id="nested-too-deep"),
        pytest.param(
            b'{"a": ' + b"9" * 5000 + b"}",
            "integer string conversion",
            id="number-too-long",
            marks=pytest.mark.skipif(
                not hasattr(sys, "set_int_max_str_digits"),
                reason="this Python reads a number of any length",
            ),
        ),
    ],
)
def test_a_file_that_cannot_be_read_is_named_with_the_reason(
    metrics_file, open_tab, warnings, content, reason
):
    metrics_file.write_bytes(content)

    title, text = open_tab()

    assert title == "No metrics data available"
    assert text.startswith(f"{metrics_file} could not be read: ")
    assert reason in text
    [warning] = warnings()
    assert warning.startswith(f"Failed to load metrics from {metrics_file}: ")
    assert reason in warning


@needs_permissions
@pytest.mark.parametrize("locked", ["file", "folder"])
def test_a_file_the_user_may_not_open_is_named(
    metrics_file, open_tab, warnings, locked
):
    metrics_file.write_text(GOOD)
    path = metrics_file if locked == "file" else metrics_file.parent
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        labels = open_tab()
    finally:
        path.chmod(mode)

    assert labels == [
        "No metrics data available",
        f"{metrics_file} could not be read: Permission denied",
    ]
    assert len(warnings()) == 1


def test_a_run_without_the_file_gets_the_advice(open_tab, warnings):
    # Guard: this run collected no metrics.
    title, text = open_tab()

    assert title == "No metrics data available"
    assert text.startswith("Run the experiment with --enable-metrics")
    assert warnings() == []


def test_a_repaired_file_is_shown_and_a_removed_one_gets_the_advice(
    metrics_file, open_tab
):
    metrics_file.write_text("[]")
    assert "could not be read" in open_tab()[1]

    metrics_file.write_text(GOOD)
    assert "Operation Timings" in open_tab()

    metrics_file.write_text("[]")
    open_tab()
    metrics_file.rename(metrics_file.with_name("old.json"))
    assert open_tab()[1].startswith("Run the experiment with --enable-metrics")


def test_the_path_is_named_without_its_control_characters(tmp_path):
    run = tmp_path / "red\x1b[31mrun"
    (run / "metrics").mkdir(parents=True)
    (run / "metrics" / "metrics.json").write_text("[]")
    service = ResultsService(str(tmp_path))

    assert service.get_metrics_error(str(run)) is None  # nothing was read yet
    service.get_metrics_data(str(run))

    assert service.get_metrics_error(str(run)) == (
        f"'{tmp_path}/red\\x1b[31mrun/metrics/metrics.json' could not be read: "
        "its top level is not a JSON object"
    )

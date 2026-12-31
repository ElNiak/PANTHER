"""The experiment's reports say how the replays of a replayed test ended.

Both Markdown writers give the same section, right after the summary of the
tests, and the machine-readable summary has the counts. A report of an
experiment that replays nothing has neither.
"""

import json

import pytest

from panther.core.reporting.experiment_reporter import ExperimentReporter
from panther.core.reporting.status_collector import REPLAYS_NOTE, ReplayCounts

OFTEN = ReplayCounts("Often", 10, passed=3, failed=2, interrupted=1, not_run=4)
CLEAN = ReplayCounts("Clean", 2, passed=2, failed=0, interrupted=0, not_run=0)


@pytest.fixture
def report(tmp_path):
    """Return a function that writes the reports of a run with one passed test."""
    folder = tmp_path / "0_Test"
    folder.mkdir()
    (folder / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test completed successfully\n", encoding="utf-8"
    )

    def write(replays, with_jinja=True):
        reporter = ExperimentReporter(tmp_path, "run", replays=replays)
        if not with_jinja:
            reporter.jinja_env = None
        assert reporter.generate_reports() == {"json": True, "markdown": True}
        return (
            json.loads((tmp_path / "experiment_summary.json").read_text("utf-8")),
            (tmp_path / "EXPERIMENT_REPORT.md").read_text("utf-8"),
        )

    return write


@pytest.mark.parametrize(
    ("counts", "text"),
    [
        (OFTEN, "3 of 10 replays passed, 2 failed, 1 interrupted, 4 not run"),
        (CLEAN, "2 of 2 replays passed"),
    ],
)
def test_the_text_leaves_out_what_did_not_happen(counts, text):
    assert str(counts) == text


@pytest.mark.parametrize("with_jinja", [True, False], ids=["jinja", "basic"])
def test_both_markdown_writers_give_the_same_section(report, with_jinja):
    summary, markdown = report([OFTEN, CLEAN], with_jinja)

    before, section = markdown.split("\n\n## Replays\n")
    assert "## Test Results Summary" in before
    assert section.startswith(
        f"{REPLAYS_NOTE}\n"
        "\n"
        "- **Often**: 3 of 10 replays passed, 2 failed, 1 interrupted, 4 not run\n"
        "- **Clean**: 2 of 2 replays passed\n"
        "\n"
        "## Individual Test Results\n"
    )
    assert [entry["test"] for entry in summary["replays"]] == ["Often", "Clean"]
    assert summary["replays"][0] == {
        "test": "Often",
        "replays": 10,
        "passed": 3,
        "failed": 2,
        "interrupted": 1,
        "not_run": 4,
    }


@pytest.mark.parametrize("with_jinja", [True, False], ids=["jinja", "basic"])
def test_every_problem_test_has_a_line_of_its_own(tmp_path, report, with_jinja):
    """One test failed with a message; two never started and have none."""
    failed = tmp_path / "1_Often_replay_1_of_3"
    failed.mkdir()
    (failed / "test.log").write_text(
        "2026-01-01 00:00:01 - ERROR - no answer\n", encoding="utf-8"
    )
    for number in (2, 3):
        (tmp_path / f"1_Often_replay_{number}_of_3").mkdir()

    _, markdown = report(None, with_jinja)

    lines = markdown.splitlines()
    first = lines.index("### ❌ Failed/Problem Tests (3)") + 1
    assert lines[first : first + 5] == [
        "- **1_Often_replay_1_of_3** - Status: Failed - Duration: 0.0s",
        "  - Error: ERROR - no answer",
        "- **1_Often_replay_2_of_3** - Status: Unknown - Duration: 0.0s",
        "- **1_Often_replay_3_of_3** - Status: Unknown - Duration: 0.0s",
        "",
    ]


@pytest.mark.parametrize(
    ("log", "after"),
    [
        ("error_category: TIMEOUT\n", "   - Error category: TIMEOUT"),
        ("", ""),
    ],
    ids=["category", "no-category"],
)
def test_the_failure_analysis_starts_each_point_on_a_new_line(
    tmp_path, report, log, after
):
    (tmp_path / "experiment.log").write_text(
        f"Fast-fail terminating\n{log}", encoding="utf-8"
    )
    failed = tmp_path / "1_Broken"
    failed.mkdir()
    (failed / "test.log").write_text("- ERROR - no answer\n", encoding="utf-8")

    _, markdown = report(None)

    lines = markdown.splitlines()
    first = lines.index("1. **Fast-fail was triggered**: Fast-fail terminating")
    assert lines[first + 1] == after
    assert "2. **Failed tests to investigate**:" in lines[first + 2 :]


@pytest.mark.parametrize("with_jinja", [True, False], ids=["jinja", "basic"])
def test_a_run_without_replays_has_no_section(report, with_jinja):
    summary, markdown = report(None, with_jinja)

    assert "Replays" not in markdown
    assert "replays passed" not in markdown
    assert "replays" not in summary

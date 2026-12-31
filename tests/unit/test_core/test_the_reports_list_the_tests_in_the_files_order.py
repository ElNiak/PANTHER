"""The experiment's reports list the tests in the order of the configuration file.

A test's folder begins with the number of its place in the file, so that number
decides, as a number: the test at place 2 stands before the one at place 10. The
replays of one test share its number and stand in the order they ran. A folder
without a number comes last.
"""

import json
import re

import pytest

from panther.core.reporting.experiment_reporter import ExperimentReporter

IN_ORDER = [
    "0_Zulu",
    "1_Often_replay_01_of_10",
    "1_Often_replay_02_of_10",
    "1_Often_replay_10_of_10",
    "2_Alpha",
    "9_3_nodes",
    "10_2_nodes",
    "11_Alpha",
    "leftover",
    "other",
]
# Neither the names' order nor the order the folders are made in is the file's
MADE = [IN_ORDER[place] for place in (6, 1, 9, 4, 0, 7, 3, 8, 5, 2)]


@pytest.fixture
def write_reports(tmp_path):
    """Return a function that writes the reports of a run with these folders."""

    def write(line, with_jinja=True):
        for name in MADE:
            analysis = tmp_path / name / "analysis"
            analysis.mkdir(parents=True)
            (tmp_path / name / "test.log").write_text(line, encoding="utf-8")
            health = [{"service_name": "server", "service_type": "iut"}]
            (analysis / "service_health.json").write_text(json.dumps(health))
        reporter = ExperimentReporter(tmp_path, "run")
        if not with_jinja:
            reporter.jinja_env = None
        assert reporter.generate_reports() == {"json": True, "markdown": True}
        return (
            json.loads((tmp_path / "experiment_summary.json").read_text("utf-8")),
            (tmp_path / "EXPERIMENT_REPORT.md").read_text("utf-8"),
        )

    return write


@pytest.mark.parametrize("with_jinja", [True, False], ids=["jinja", "basic"])
@pytest.mark.parametrize(
    "line",
    [
        "2026-01-01 00:00:01 [INFO] - test completed successfully\n",
        "2026-01-01 00:00:01 [ERROR] - test failed\n",
    ],
    ids=["passed", "failed"],
)
def test_the_tests_stand_in_the_files_order(write_reports, line, with_jinja):
    summary, markdown = write_reports(line, with_jinja)

    assert [test["name"] for test in summary["tests"]["results"]] == IN_ORDER
    assert re.findall(r"- \*\*(\w+)\*\* - ", markdown) == IN_ORDER


@pytest.mark.parametrize("with_jinja", [True, False], ids=["jinja", "basic"])
def test_the_service_health_stands_in_the_files_order(write_reports, with_jinja):
    _, markdown = write_reports("no outcome\n", with_jinja)

    listed = re.findall(r"^### Test: (\w+)$", markdown, re.MULTILINE)
    assert listed == IN_ORDER
    assert markdown.count("| server |") == len(IN_ORDER)

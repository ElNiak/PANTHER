"""Tests for panther.core.reporting.experiment_reporter."""

import json

import panther
from panther.core.reporting.experiment_reporter import ExperimentReporter


def _make_minimal_experiment_dir(tmp_path):
    """Create a minimal experiment directory that produces a report."""
    exp_dir = tmp_path / "2026-01-01_00-00-00"
    exp_dir.mkdir()
    (exp_dir / "experiment.log").write_text(
        "2026-01-01 00:00:00 [INFO] - test - Experiment started\n"
        "2026-01-01 00:01:00 [INFO] - test - Experiment completed\n"
    )
    test_dir = exp_dir / "0_Test"
    test_dir.mkdir()
    (test_dir / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test completed successfully\n"
    )
    return exp_dir


class TestMarkdownReportEscaping:
    """Verify Markdown reports don't have HTML entity escaping."""

    def test_markdown_report_no_html_escaping(self, tmp_path):
        """Markdown reports should not have HTML entity escaping."""
        exp_dir = tmp_path / "2026-01-01_00-00-00"
        exp_dir.mkdir()
        (exp_dir / "experiment.log").write_text(
            '2026-01-01 00:00:00 [INFO] - test - Error: "something failed"\n'
            "2026-01-01 00:01:00 [INFO] - test - Done\n"
        )
        test_dir = exp_dir / "0_Test"
        test_dir.mkdir()
        (test_dir / "test.log").write_text(
            '2026-01-01 00:00:00 [ERROR] - test - Failed: "assertion error"\n'
        )

        reporter = ExperimentReporter(exp_dir, "2026-01-01_00-00-00")
        reporter.generate_reports()

        report_path = exp_dir / "EXPERIMENT_REPORT.md"
        if report_path.exists():
            content = report_path.read_text()
            assert (
                "&#34;" not in content
            ), "Markdown report should not contain HTML entities"
            assert (
                "&amp;" not in content
            ), "Markdown report should not contain HTML entities"


class TestMarkdownNewlines:
    """Verify Markdown sections are properly separated by newlines."""

    def test_markdown_sections_separated_by_newlines(self, tmp_path):
        """Markdown sections should not be concatenated on single lines."""
        exp_dir = _make_minimal_experiment_dir(tmp_path)

        reporter = ExperimentReporter(exp_dir, "2026-01-01_00-00-00")
        reporter.generate_reports()

        report_path = exp_dir / "EXPERIMENT_REPORT.md"
        assert report_path.exists(), "Report should be generated"
        content = report_path.read_text()

        # No two markdown list items should be concatenated on the same line
        assert "0- " not in content, "Skipped and Success Rate concatenated"

    def test_markdown_list_items_on_separate_lines(self, tmp_path):
        """Each markdown list item should be on its own line."""
        exp_dir = _make_minimal_experiment_dir(tmp_path)

        reporter = ExperimentReporter(exp_dir, "2026-01-01_00-00-00")
        reporter.generate_reports()

        report_path = exp_dir / "EXPERIMENT_REPORT.md"
        content = report_path.read_text()

        # Find all lines that start with "- **" (markdown list items)
        lines = content.split("\n")
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("- **"):
                # Should not contain another "- **" on the same line
                rest = stripped[4:]
                assert (
                    "- **" not in rest
                ), f"Multiple list items on line {i + 1}: {stripped}"


def _add_failed_test(exp_dir, name, log_line):
    """Add a test its analysis graded as failed, and return its report line.

    Args:
        exp_dir: The experiment directory.
        name: The test directory's name.
        log_line: The message of the test log's middle line, level included.
            The report reads the test's error text and fast-fail flag from it.
    """
    analysis = exp_dir / name / "analysis"
    analysis.mkdir(parents=True)
    (analysis / "analysis_results.json").write_text('{"tester": {"passed": false}}')
    (exp_dir / name / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test - Starting\n"
        f"2026-01-01 00:00:02 {log_line}\n"
        "2026-01-01 00:00:03 [INFO] - test - Done\n"
    )
    return f"- **{name}** - Status: Failed - Duration: 2.0s"


def _report_lines(exp_dir):
    """Generate the experiment's reports and return the Markdown one's lines."""
    ExperimentReporter(exp_dir, exp_dir.name).generate_reports()
    return (exp_dir / "EXPERIMENT_REPORT.md").read_text(encoding="utf-8").splitlines()


class TestFailedTestLines:
    """Verify a failed test and each detail of it keep a line of their own."""

    def test_failed_tests_keep_one_line_each(self, tmp_path):
        """Two tests without error text and one with it give four lines."""
        exp_dir = _make_minimal_experiment_dir(tmp_path)
        first = _add_failed_test(exp_dir, "1_Quiet", "[INFO] - test - Graded")
        second = _add_failed_test(exp_dir, "2_Quiet", "[INFO] - test - Graded")
        third = _add_failed_test(exp_dir, "3_Loud", "[ERROR] - deploy - No image")

        lines = _report_lines(exp_dir)

        start = lines.index("### ❌ Failed/Problem Tests (3)") + 1
        section = lines[start : start + 4]
        # The tests come in the directory's own order
        assert sorted(section) == sorted(
            [first, second, third, "  - Error: deploy - No image"]
        )
        assert section[section.index(third) + 1] == "  - Error: deploy - No image"
        assert lines[start + 4] == ""

    def test_a_fast_fail_flag_follows_its_test_on_its_own_line(self, tmp_path):
        """The flag of a test without error text is not joined to the test."""
        exp_dir = _make_minimal_experiment_dir(tmp_path)
        test = _add_failed_test(
            exp_dir, "1_Quiet", "[INFO] - test - Fast-fail triggered"
        )

        lines = _report_lines(exp_dir)

        assert lines[lines.index(test) + 1] == "  - ⚡ Fast-fail triggered"

    def test_the_fast_fail_category_follows_its_reason_on_its_own_line(self, tmp_path):
        """The failure analysis gives the reason and the category a line each."""
        exp_dir = _make_minimal_experiment_dir(tmp_path)
        with open(exp_dir / "experiment.log", "a", encoding="utf-8") as log:
            log.write(
                "2026-01-01 00:01:01 [INFO] - test - Fast-fail terminating, "
                "error_category: DOCKER_BUILD\n"
            )

        lines = _report_lines(exp_dir)

        reason = lines.index("1. **Fast-fail was triggered**: Fast-fail terminating")
        assert lines[reason + 1] == "   - Error category: DOCKER_BUILD"


class TestReportVersion:
    """Verify reports carry the installed PANTHER version."""

    def test_reports_name_the_package_version(self, tmp_path):
        """Both reports state panther.__version__ as the PANTHER version."""
        exp_dir = _make_minimal_experiment_dir(tmp_path)

        reporter = ExperimentReporter(exp_dir, "2026-01-01_00-00-00")
        reporter.generate_reports()

        summary = json.loads((exp_dir / "experiment_summary.json").read_text())
        assert summary["report_metadata"]["panther_version"] == panther.__version__
        content = (exp_dir / "EXPERIMENT_REPORT.md").read_text()
        assert f"**PANTHER Version**: {panther.__version__}" in content

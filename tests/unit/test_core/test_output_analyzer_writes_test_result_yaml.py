"""The output analyzer writes each test's results and reports who passed.

``OutputAnalyzer.run_tester_analysis`` saves the tester results as JSON under
``<test>/analysis/`` and as ``<test>/<test>_result.yaml``. The YAML copy is made
from a JSON round trip, so a value JSON writes as a string (a ``Path``, say)
lands as that string, and the YAML writers write plain YAML only.

Its completed event counts a tester as passed only when the tester's own results
say so; a completed analysis alone is no pass.
"""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import TesterAnalysisCompletedEvent
from panther.core.reporting.result_serialization import (
    save_experiment_result,
    save_test_result,
)
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.plugins.services.testers.tester_interface import ITesterManager

TEST_NAME = "0_handshake"


def make_test_case(tmp_path, *testers, emitter_registry=None):
    """Return a stand-in test case holding the testers, its directory created."""
    test_dir = tmp_path / "experiment" / TEST_NAME
    test_dir.mkdir(parents=True)
    return SimpleNamespace(
        logger=logging.Logger("test_output_analyzer", logging.DEBUG),
        emitter_registry=emitter_registry,
        service_managers=list(testers),
        test_experiment_dir=test_dir,
        test_name=TEST_NAME,
    )


def make_tester(results, name="ivy_tester"):
    """Return a stand-in tester whose one analysis returns or raises ``results``."""
    tester = Mock(spec=ITesterManager)
    tester.service_name = name
    tester.analyze_outputs.side_effect = [results]
    return tester


def analyze_and_read_the_completed_event(tmp_path, *testers):
    """Run the testers' analysis; return its results and its completed event."""
    event_manager = Mock()
    test_case = make_test_case(
        tmp_path,
        *testers,
        emitter_registry=SimpleNamespace(
            service_emitter=ServiceEventEmitter(event_manager)
        ),
    )

    analysis = OutputAnalyzer(test_case).run_tester_analysis({"logs": {}})

    sent = [call.args[0] for call in event_manager.notify.call_args_list]
    (completed,) = [e for e in sent if isinstance(e, TesterAnalysisCompletedEvent)]
    return analysis, completed


def test_the_tester_results_are_written_as_yaml_in_the_test_directory(tmp_path):
    results = {"verdict": "pass", "trace": Path("/tmp/trace.txt"), "checks": 3}
    test_case = make_test_case(tmp_path, make_tester(results))

    analysis = OutputAnalyzer(test_case).run_tester_analysis({"logs": {}})

    yaml_file = test_case.test_experiment_dir / f"{TEST_NAME}_result.yaml"
    assert yaml_file.is_file()
    written = yaml.safe_load(yaml_file.read_text())
    assert written["ivy_tester"]["status"] == "completed"
    assert written["ivy_tester"]["results"] == {
        "verdict": "pass",
        "trace": "/tmp/trace.txt",
        "checks": 3,
    }
    assert set(written) == set(analysis)
    # The JSON files are still written beside it.
    analysis_dir = test_case.test_experiment_dir / "analysis"
    assert json.loads((analysis_dir / "analysis_results.json").read_text()) == written
    assert (analysis_dir / "ivy_tester_results.json").is_file()


def test_a_corrupt_test_metrics_file_does_not_fail_the_tester(tmp_path):
    test_case = make_test_case(tmp_path, make_tester({"verdict": "pass"}))
    (test_case.test_experiment_dir / "metrics.json").write_text("{not json")

    analysis = OutputAnalyzer(test_case).run_tester_analysis({"logs": {}})

    assert analysis["ivy_tester"]["status"] == "completed"
    assert "error" not in analysis["ivy_tester"]


@pytest.mark.parametrize(
    ("results", "passed", "count"),
    [
        ({"passed": True}, True, "1/1"),
        ({"passed": 1}, True, "1/1"),
        ({"passed": False, "failed_checks": ["a violation"]}, False, "0/1"),
        ({"passed": None}, False, "0/1"),
        ({"verdict": "pass"}, False, "0/1"),
        (["passed"], False, "0/1"),
    ],
    ids=["passed", "truthy", "failed", "none", "no-passed-key", "a-list"],
)
def test_a_completed_analysis_counts_as_passed_only_when_its_results_say_so(
    tmp_path, results, passed, count
):
    """The event's verdict and its count follow the results' own ``passed``."""
    analysis, event = analyze_and_read_the_completed_event(
        tmp_path, make_tester(results)
    )

    assert event.data["passed"] is passed
    details = event.data["detailed_results"]
    assert details["summary"] == f"Analysis completed: {count} testers passed"
    # The analysis itself did complete, and the event carries what it found.
    assert analysis["ivy_tester"]["status"] == "completed"
    assert details["findings"]["ivy_tester"]["results"] == results


@pytest.mark.parametrize(
    "other",
    [{"passed": False}, RuntimeError("boom"), None],
    ids=["failed", "raised", "no-results"],
)
def test_one_tester_that_did_not_pass_among_two_fails_the_analysis(tmp_path, other):
    """The count is out of every tester, whether its analysis completed or not."""
    _, event = analyze_and_read_the_completed_event(
        tmp_path,
        make_tester({"passed": True}, name="first"),
        make_tester(other, name="second"),
    )

    assert event.data["passed"] is False
    assert event.data["detailed_results"]["summary"] == (
        "Analysis completed: 1/2 testers passed"
    )


@pytest.mark.parametrize(
    "write",
    [
        lambda out, data: save_experiment_result(out, data),
        lambda out, data: save_test_result(out, TEST_NAME, data),
    ],
    ids=["experiment", "test"],
)
def test_the_yaml_writers_refuse_a_value_plain_yaml_cannot_hold(tmp_path, write):
    with pytest.raises(yaml.representer.RepresenterError):
        write(str(tmp_path), {"trace": Path("/tmp/trace.txt")})


@pytest.mark.parametrize(
    "write",
    [
        lambda out, data: save_experiment_result(out, data),
        lambda out, data: save_test_result(out, TEST_NAME, data),
    ],
    ids=["experiment", "test"],
)
def test_the_yaml_writers_write_plain_data_that_reads_back(tmp_path, write):
    data = {"verdict": "pass", "checks": [1, 2], "nested": {"ok": True}}

    written = Path(write(str(tmp_path), data))

    assert yaml.safe_load(written.read_text()) == data

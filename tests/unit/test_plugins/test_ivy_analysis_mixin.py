"""Unit tests for IvyAnalysisMixin verdict determination and output parsing."""

import json
import logging
from types import SimpleNamespace

import pytest

ivy_analysis = pytest.importorskip(
    "panther.plugins.services.testers.panther_ivy.ivy_analysis_mixin",
    reason="panther_ivy submodule not available",
)
IvyAnalysisMixin = ivy_analysis.IvyAnalysisMixin


class ConcreteIvyAnalyzer(IvyAnalysisMixin):
    """Concrete test class that mixes in IvyAnalysisMixin."""

    def __init__(self, test_folder):
        self.logger = logging.getLogger("test_ivy_analysis")
        self.collected_outputs = {}
        # The analysis opens a file only below the folder of its test
        self.test_case = SimpleNamespace(test_experiment_dir=test_folder)


@pytest.fixture
def analyzer(tmp_path):
    return ConcreteIvyAnalyzer(tmp_path)


@pytest.fixture
def server_analyzer(tmp_path):
    """An analyzer running on the Ivy tester's own manager, ivy_server."""
    analyzer = ConcreteIvyAnalyzer(tmp_path)
    analyzer.service_name = "ivy_server"
    return analyzer


def _write_outputs(folder, file_contents):
    """Write each output to a file in the folder and return the collected dict.

    The tester's own row also reads the files beside its stdout file, such as
    compile/compilation_status.txt, so the folder is the test's own.
    """
    outputs = {}
    for key, content in file_contents.items():
        path = folder / f"{key}.txt"
        path.write_text(content)
        outputs[key] = str(path)
    return outputs


# ---------------------------------------------------------------------------
# _parse_output_key
# ---------------------------------------------------------------------------


class TestParseOutputKey:
    """Tests for _parse_output_key handling all key formats."""

    def test_runtime_stdout_key(self, analyzer):
        service, otype = analyzer._parse_output_key("runtime_stdout_ivy_server")
        assert service == "ivy_server"
        assert otype == "stdout"

    def test_runtime_stderr_key(self, analyzer):
        service, otype = analyzer._parse_output_key("runtime_stderr_ivy_server")
        assert service == "ivy_server"
        assert otype == "stderr"

    def test_compilation_status_key(self, analyzer):
        """compilation_status_ivy_server must parse correctly (was broken)."""
        service, otype = analyzer._parse_output_key("compilation_status_ivy_server")
        assert service == "ivy_server"
        assert otype == "compile_status"

    def test_compile_status_key(self, analyzer):
        service, otype = analyzer._parse_output_key("compile_status_ivy_server")
        assert service == "ivy_server"
        assert otype == "compile_status"

    def test_infix_compile_status(self, analyzer):
        service, otype = analyzer._parse_output_key("ivy_compile_status_ivy_server")
        assert service == "ivy_server"
        assert otype == "compile_status"

    def test_infix_compilation_status(self, analyzer):
        service, otype = analyzer._parse_output_key("ivy_compilation_status_ivy_server")
        assert service == "ivy_server"
        assert otype == "compile_status"

    def test_test_results_key(self, analyzer):
        service, otype = analyzer._parse_output_key("runtime_test_results_ivy_server")
        assert service == "ivy_server"
        assert otype == "test_results"

    def test_unknown_key(self, analyzer):
        service, otype = analyzer._parse_output_key("random_garbage")
        assert service is None
        assert otype is None


# ---------------------------------------------------------------------------
# _determine_ivy_verdict
# ---------------------------------------------------------------------------


class TestDetermineIvyVerdict:
    """Tests for IVY-specific verdict determination."""

    def test_assumption_failed_returns_non_compliant(self, analyzer):
        stdout = 'assumption_failed("quic_packet.ivy: line 597")\n'
        result = analyzer._determine_ivy_verdict(stdout, "")
        assert result["verdict"] == "NON_COMPLIANT"
        assert len(result["assumption_failures"]) == 1
        assert "line 597" in result["assumption_failures"][0]

    def test_multiple_assumption_failures(self, analyzer):
        stdout = (
            'assumption_failed("quic_packet.ivy: line 597")\n'
            "> quic_packet\n"
            'assumption_failed("quic_packet.ivy: line 602")\n'
        )
        result = analyzer._determine_ivy_verdict(stdout, "")
        assert result["verdict"] == "NON_COMPLIANT"
        assert len(result["assumption_failures"]) == 2

    def test_test_completed_no_failures_returns_no_violation(self, analyzer):
        stdout = "> quic_connected\n< quic_packet\ntest_completed\n"
        result = analyzer._determine_ivy_verdict(stdout, "")
        assert result["verdict"] == "NO_VIOLATION_FOUND"
        assert result["assumption_failures"] == []

    def test_assumption_failed_overrides_test_completed(self, analyzer):
        """If both markers present, assumption_failed takes priority."""
        stdout = 'assumption_failed("quic_packet.ivy: line 100")\n' "test_completed\n"
        result = analyzer._determine_ivy_verdict(stdout, "")
        assert result["verdict"] == "NON_COMPLIANT"

    def test_segfault_returns_tester_crash(self, analyzer):
        result = analyzer._determine_ivy_verdict("", "Segmentation fault (core dumped)")
        assert result["verdict"] == "TESTER_CRASH"

    def test_sigsegv_returns_tester_crash(self, analyzer):
        result = analyzer._determine_ivy_verdict("", "signal: SIGSEGV")
        assert result["verdict"] == "TESTER_CRASH"

    def test_connection_reset_returns_iut_crash(self, analyzer):
        result = analyzer._determine_ivy_verdict("", "connection reset by peer")
        assert result["verdict"] == "IUT_CRASH"

    def test_protocol_activity_no_markers_returns_inconclusive(self, analyzer):
        """Activity without assumption_failed or test_completed -> INCONCLUSIVE."""
        stdout = (
            "< show_socket_debug_event\n"
            "> frame.crypto.handle\n"
            "< prot.show_header\n"
        )
        result = analyzer._determine_ivy_verdict(stdout, "")
        assert result["verdict"] == "INCONCLUSIVE"
        assert result["assumption_failures"] == []
        assert any("Protocol activity" in d for d in result["details"])

    def test_protocol_activity_with_assumption_failed_returns_non_compliant(
        self, analyzer
    ):
        """assumption_failed takes priority over protocol activity."""
        stdout = (
            "< show_socket_debug_event\n"
            "> frame.crypto.handle\n"
            'assumption_failed("quic_packet.ivy: line 200")\n'
            "< prot.show_header\n"
        )
        result = analyzer._determine_ivy_verdict(stdout, "")
        assert result["verdict"] == "NON_COMPLIANT"
        assert len(result["assumption_failures"]) == 1

    def test_no_output_returns_unknown(self, analyzer):
        result = analyzer._determine_ivy_verdict("", "")
        assert result["verdict"] == "UNKNOWN"

    def test_none_output_returns_unknown(self, analyzer):
        result = analyzer._determine_ivy_verdict("", "")
        assert result["verdict"] == "UNKNOWN"


# ---------------------------------------------------------------------------
# _check_compilation_status
# ---------------------------------------------------------------------------


class TestCheckCompilationStatus:
    """Tests for compilation status checking with both key variants."""

    def test_compile_status_key_succeeded(self, analyzer):
        outputs = {"compile_status": "Compilation succeeded"}
        assert analyzer._check_compilation_status(outputs) is True

    def test_compilation_status_key_succeeded(self, analyzer):
        """compilation_status key variant (from Docker Compose collector)."""
        outputs = {"compilation_status": "Compilation succeeded"}
        assert analyzer._check_compilation_status(outputs) is True

    def test_compilation_failed(self, analyzer):
        outputs = {"compile_status": "Compilation failed"}
        assert analyzer._check_compilation_status(outputs) is False

    def test_stderr_lifecycle_evidence(self, analyzer):
        outputs = {"stderr": "starting runtime phase\ncall_generating ..."}
        assert analyzer._check_compilation_status(outputs) is True

    def test_no_evidence(self, analyzer):
        outputs = {"stderr": "some random output"}
        assert analyzer._check_compilation_status(outputs) is False


# ---------------------------------------------------------------------------
# _verify_test_execution
# ---------------------------------------------------------------------------


class TestVerifyTestExecution:
    """Tests for IVY-specific test execution verification."""

    def test_protocol_event_markers(self, analyzer):
        outputs = {"stdout": "> quic_connected\n< quic_packet\n"}
        assert analyzer._verify_test_execution(outputs) is True

    def test_assumption_failed_proves_execution(self, analyzer):
        outputs = {"stdout": 'assumption_failed("quic_packet.ivy: line 597")'}
        assert analyzer._verify_test_execution(outputs) is True

    def test_test_completed_proves_execution(self, analyzer):
        outputs = {"stdout": "test_completed"}
        assert analyzer._verify_test_execution(outputs) is True

    def test_stderr_lifecycle_proves_execution(self, analyzer):
        outputs = {"stderr": "call_generating cycles = 100"}
        assert analyzer._verify_test_execution(outputs) is True

    def test_no_evidence(self, analyzer):
        outputs = {"stdout": "some random text", "stderr": "some random stderr"}
        assert analyzer._verify_test_execution(outputs) is False


# ---------------------------------------------------------------------------
# Integration: analyze_outputs_with_data
# ---------------------------------------------------------------------------


class TestAnalyzeOutputsIntegration:
    """Integration tests for the full analysis pipeline."""

    def test_assumption_failed_gives_non_compliant_verdict(
        self, server_analyzer, tmp_path
    ):
        file_contents = {
            "compilation_status_ivy_server": "Compilation succeeded\n",
            "runtime_stdout_ivy_server": (
                '> quic_connected\nassumption_failed("quic_packet.ivy: line 597")\n'
            ),
            "runtime_stderr_ivy_server": (
                "starting runtime phase\ncall_generating\ncycles = 100\n"
            ),
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is False
        ivy_result = result["detailed_results"]["ivy_server"]
        assert ivy_result["verdict"] == "NON_COMPLIANT"
        assert ivy_result["execution_successful"] is False
        assert ivy_result["compilation_succeeded"] is True
        assert ivy_result["test_executed"] is True
        assert any("assumption_failed" in msg for msg in ivy_result["error_messages"])

    def test_test_completed_gives_no_violation_found(self, server_analyzer, tmp_path):
        file_contents = {
            "compilation_status_ivy_server": "Compilation succeeded\n",
            "runtime_stdout_ivy_server": (
                "> quic_connected\n< quic_packet\ntest_completed\n"
            ),
            "runtime_stderr_ivy_server": (
                "starting runtime phase\ncall_generating\ncycles = 100\n"
            ),
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is True
        ivy_result = result["detailed_results"]["ivy_server"]
        assert ivy_result["verdict"] == "NO_VIOLATION_FOUND"
        assert ivy_result["execution_successful"] is True

    def test_protocol_activity_no_markers_gives_inconclusive(
        self, server_analyzer, tmp_path
    ):
        """Protocol activity, but no assumption_failed and no test_completed."""
        file_contents = {
            "compilation_status_ivy_server": "Compilation succeeded\n",
            "runtime_stdout_ivy_server": (
                "< show_socket_debug_event\n"
                "< prot.show_header\n"
                "> frame.crypto.handle\n"
                "< show_socket_debug_event\n"
                "> frame.ack.handle\n"
            ),
            "runtime_stderr_ivy_server": (
                "Starting RUNTIME phase\ncall_generating\ncycles = 50\n"
            ),
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is False
        ivy_result = result["detailed_results"]["ivy_server"]
        assert ivy_result["verdict"] == "INCONCLUSIVE"
        assert ivy_result["execution_successful"] is False
        assert ivy_result["compilation_succeeded"] is True
        assert ivy_result["test_executed"] is True

    def test_tester_crash_gives_tester_crash_verdict(self, server_analyzer, tmp_path):
        file_contents = {
            "compilation_status_ivy_server": "Compilation succeeded\n",
            "runtime_stdout_ivy_server": "",
            "runtime_stderr_ivy_server": "Segmentation fault (core dumped)\n",
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is False
        ivy_result = result["detailed_results"]["ivy_server"]
        assert ivy_result["verdict"] == "TESTER_CRASH"
        assert ivy_result["execution_successful"] is False

    def test_passed_requires_decisive_verdict(self, server_analyzer, tmp_path):
        """Ivy has NO_VIOLATION_FOUND, picoquic has UNKNOWN -> passed: true.

        Only when all compilations succeed.
        """
        file_contents = {
            "compilation_status_ivy_server": "Compilation succeeded\n",
            "runtime_stdout_ivy_server": (
                "> quic_connected\n< quic_packet\ntest_completed\n"
            ),
            "runtime_stderr_ivy_server": (
                "starting runtime phase\ncall_generating\ncycles = 100\n"
            ),
            # picoquic has no IVY markers -> UNKNOWN verdict
            # but must have compilation evidence for passed=True
            "runtime_stdout_picoquic_server": "some picoquic output\n",
            "runtime_stderr_picoquic_server": "starting runtime phase\ncall_generating\n",
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is True
        ivy_result = result["detailed_results"]["ivy_server"]
        assert ivy_result["verdict"] == "NO_VIOLATION_FOUND"

    def test_non_compliant_overrides_iut_success(self, server_analyzer, tmp_path):
        """Ivy has NON_COMPLIANT, picoquic has execution_successful: true -> not passed."""
        file_contents = {
            "compilation_status_ivy_server": "Compilation succeeded\n",
            "runtime_stdout_ivy_server": (
                '> quic_connected\nassumption_failed("quic_packet.ivy: line 200")\n'
            ),
            "runtime_stderr_ivy_server": (
                "starting runtime phase\ncall_generating\ncycles = 100\n"
            ),
            # picoquic compiled and ran fine
            "runtime_stdout_picoquic_server": "some picoquic output\n",
            "runtime_stderr_picoquic_server": "starting runtime phase\n",
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        # NON_COMPLIANT from ivy must override picoquic success
        assert result["passed"] is False
        ivy_result = result["detailed_results"]["ivy_server"]
        assert ivy_result["verdict"] == "NON_COMPLIANT"
        rows = result["detailed_results"].values()
        assert all(row["compilation_succeeded"] for row in rows)

    def test_no_verdict_means_not_passed(self, server_analyzer, tmp_path):
        """Neither service's output holds a verdict -> passed: false."""
        file_contents = {
            "runtime_stdout_ivy_server": "some non-IVY output\n",
            "runtime_stderr_ivy_server": "some random stderr\n",
            "runtime_stdout_picoquic_server": "some picoquic output\n",
            "runtime_stderr_picoquic_server": "picoquic running\n",
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is False
        rows = result["detailed_results"]
        assert rows["ivy_server"]["verdict"] == "INCONCLUSIVE"
        assert rows["picoquic_server"]["verdict"] == "UNKNOWN"

    def test_failures_not_discarded_when_passed(self, server_analyzer, tmp_path):
        """When passed is true, failures list should still contain any collected failures."""
        file_contents = {
            "compilation_status_ivy_server": "Compilation succeeded\n",
            "runtime_stdout_ivy_server": (
                "> quic_connected\n< quic_packet\ntest_completed\n"
            ),
            "runtime_stderr_ivy_server": (
                "starting runtime phase\ncall_generating\ncycles = 100\n"
            ),
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is True
        # failures key should exist and be a list (not suppressed)
        assert isinstance(result["failures"], list)


# ---------------------------------------------------------------------------
# StatusCollector tests
# ---------------------------------------------------------------------------


class TestStatusCollector:
    """The status comes from the analysis or a real event, not from a bare word."""

    def test_status_from_analysis_results_json(self, tmp_path):
        """Mock test directory with analysis_results.json -> correct status."""
        from panther.core.reporting.status_collector import StatusCollector, TestStatus

        # Create experiment dir structure
        experiment_dir = tmp_path / "experiment"
        experiment_dir.mkdir()
        test_dir = experiment_dir / "test_0"
        test_dir.mkdir()
        analysis_dir = test_dir / "analysis"
        analysis_dir.mkdir()

        # Write analysis results indicating pass
        import json

        analysis_results = {
            "ivy_tester": {"results": {"passed": True, "verdict": "NO_VIOLATION_FOUND"}}
        }
        (analysis_dir / "analysis_results.json").write_text(
            json.dumps(analysis_results)
        )

        # Write a test.log that would falsely match old broad patterns
        (test_dir / "test.log").write_text(
            "2026-02-17 18:02:05 INFO Starting test\n"
            "wait timeout: 200\n"
            "error_handler configured\n"
            "2026-02-17 18:05:10 INFO Test complete\n"
        )

        collector = StatusCollector(experiment_dir)
        content = (test_dir / "test.log").read_text()
        status = collector._determine_test_status(content, test_dir)
        assert status == TestStatus.PASSED

    def test_status_from_analysis_results_failed(self, tmp_path):
        """analysis_results.json with passed=false -> FAILED status."""
        from panther.core.reporting.status_collector import StatusCollector, TestStatus

        experiment_dir = tmp_path / "experiment"
        experiment_dir.mkdir()
        test_dir = experiment_dir / "test_0"
        test_dir.mkdir()
        analysis_dir = test_dir / "analysis"
        analysis_dir.mkdir()

        import json

        analysis_results = {
            "ivy_tester": {"results": {"passed": False, "verdict": "NON_COMPLIANT"}}
        }
        (analysis_dir / "analysis_results.json").write_text(
            json.dumps(analysis_results)
        )

        (test_dir / "test.log").write_text("2026-02-17 18:02:05 INFO Starting test\n")

        collector = StatusCollector(experiment_dir)
        content = (test_dir / "test.log").read_text()
        status = collector._determine_test_status(content, test_dir)
        assert status == TestStatus.FAILED

    def test_bare_error_word_does_not_trigger_failure(self, tmp_path):
        """Log containing 'error' as part of config/names should NOT match."""
        from panther.core.reporting.status_collector import StatusCollector, TestStatus

        experiment_dir = tmp_path / "experiment"
        experiment_dir.mkdir()
        test_dir = experiment_dir / "test_0"
        test_dir.mkdir()

        (test_dir / "test.log").write_text(
            "2026-02-17 18:02:05 INFO error_handler configured\n"
            "wait timeout: 200\n"
            "error threshold set to 5\n"
        )

        collector = StatusCollector(experiment_dir)
        content = (test_dir / "test.log").read_text()
        status = collector._determine_test_status(content, test_dir)
        # Should NOT be TIMEOUT or FAILED — bare words no longer match
        assert status == TestStatus.UNKNOWN

    def test_fast_fail_not_triggered_by_generic_error(self, tmp_path):
        """Log containing 'error' and 'critical' separately should NOT trigger fast-fail."""
        from panther.core.reporting.status_collector import StatusCollector

        experiment_dir = tmp_path / "experiment"
        experiment_dir.mkdir()
        test_dir = experiment_dir / "test_0"
        test_dir.mkdir()

        # Log has "critical" and "error" as separate words, NOT "critical error"
        (test_dir / "test.log").write_text(
            "2026-02-17 18:02:05 INFO critical configuration loaded\n"
            "2026-02-17 18:02:06 INFO error_handler initialized\n"
            "2026-02-17 18:05:10 INFO Execution completed\n"
        )

        collector = StatusCollector(experiment_dir)
        result = collector._extract_test_result(test_dir)
        assert result is not None
        assert result.fast_fail_triggered is False

    def test_fast_fail_triggered_by_actual_event(self, tmp_path):
        """Log with actual fast-fail event SHOULD trigger."""
        from panther.core.reporting.status_collector import StatusCollector

        experiment_dir = tmp_path / "experiment"
        experiment_dir.mkdir()
        test_dir = experiment_dir / "test_0"
        test_dir.mkdir()

        (test_dir / "test.log").write_text(
            "2026-02-17 18:02:05 INFO Starting test\n"
            "2026-02-17 18:03:00 CRITICAL fast-fail triggered due to docker build failure\n"
            "2026-02-17 18:03:01 INFO Test stopped\n"
        )

        collector = StatusCollector(experiment_dir)
        result = collector._extract_test_result(test_dir)
        assert result is not None
        assert result.fast_fail_triggered is True


# ---------------------------------------------------------------------------
# A run whose compilation failed does not pass
# ---------------------------------------------------------------------------


class TestCompilationFailurePreventsPass:
    """The passed logic must check compilation_succeeded."""

    def test_compilation_failed_overrides_no_violation(self, server_analyzer, tmp_path):
        """NO_VIOLATION_FOUND verdict but compilation failed -> passed=False."""
        file_contents = {
            "compilation_status_ivy_server": "Compilation failed\n",
            "runtime_stdout_ivy_server": (
                "> quic_connected\n< quic_packet\ntest_completed\n"
            ),
            "runtime_stderr_ivy_server": "some output\n",
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is False

    def test_compilation_succeeded_allows_pass(self, server_analyzer, tmp_path):
        """NO_VIOLATION_FOUND + compilation succeeded -> passed=True."""
        file_contents = {
            "compilation_status_ivy_server": "Compilation succeeded\n",
            "runtime_stdout_ivy_server": ("> quic_connected\ntest_completed\n"),
            "runtime_stderr_ivy_server": ("starting runtime phase\ncall_generating\n"),
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = server_analyzer.analyze_outputs_with_data(outputs)
        assert result["passed"] is True


# ---------------------------------------------------------------------------
# Flexible compilation status detection
# ---------------------------------------------------------------------------


class TestFlexibleCompilationStatus:
    """The compilation status is read in several formats."""

    def test_status_succeeded(self, analyzer):
        outputs = {"compile_status": "succeeded"}
        assert analyzer._check_compilation_status(outputs) is True

    def test_status_success(self, analyzer):
        outputs = {"compile_status": "success"}
        assert analyzer._check_compilation_status(outputs) is True

    def test_status_ok(self, analyzer):
        outputs = {"compile_status": "ok"}
        assert analyzer._check_compilation_status(outputs) is True

    def test_status_failed(self, analyzer):
        outputs = {"compile_status": "failed"}
        assert analyzer._check_compilation_status(outputs) is False

    def test_status_error(self, analyzer):
        outputs = {"compile_status": "error during compilation"}
        assert analyzer._check_compilation_status(outputs) is False


# ---------------------------------------------------------------------------
# Duplicate failure deduplication
# ---------------------------------------------------------------------------


class TestFailureDeduplication:
    """A failure that several services report is listed once."""

    def test_duplicate_errors_not_repeated(self, analyzer, tmp_path):
        """Same error from multiple services should appear only once."""
        file_contents = {
            "runtime_stdout_ivy_server": "some output\n",
            "runtime_stderr_ivy_server": "error: No such file or directory\n",
            "runtime_stdout_ivy_client": "some output\n",
            "runtime_stderr_ivy_client": "error: No such file or directory\n",
        }
        outputs = _write_outputs(tmp_path, file_contents)
        result = analyzer.analyze_outputs_with_data(outputs)
        # Check for no duplicates in failures
        assert len(result["failures"]) == len(set(result["failures"]))


# ---------------------------------------------------------------------------
# A tester cut off before its test ended
# ---------------------------------------------------------------------------


class TestCutOffTesterIsInconclusive:
    """Protocol events with no test_completed: the run did not test the IUT."""

    def _outputs(self, tmp_path, stdout):
        files = {
            "compilation_status_ivy_tester": "Compilation succeeded\n",
            "runtime_stdout_ivy_tester": stdout,
            "runtime_stderr_ivy_tester": (
                "Starting RUNTIME phase\ncall_generating\ncycles = 3\n"
            ),
        }
        outputs = {}
        for key, content in files.items():
            path = tmp_path / (key + ".txt")
            path.write_text(content)
            outputs[key] = str(path)
        return outputs

    def test_cut_off_tester_is_inconclusive_and_not_passed(
        self, tester_analyzer, tmp_path
    ):
        stdout = "< show_tcp_accepted\n< recv_bgp_open_message(0x1,0x2,{})\n"
        result = tester_analyzer.analyze_outputs_with_data(
            self._outputs(tmp_path, stdout)
        )
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["service_status"] == "inconclusive"
        assert tester["execution_successful"] is False
        assert any("test_completed" in m for m in tester["error_messages"])
        assert result["passed"] is False

    def test_the_same_events_with_test_completed_pass(self, tester_analyzer, tmp_path):
        stdout = (
            "< show_tcp_accepted\n< recv_bgp_open_message(0x1,0x2,{})\n"
            "test_completed\n"
        )
        result = tester_analyzer.analyze_outputs_with_data(
            self._outputs(tmp_path, stdout)
        )
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NO_VIOLATION_FOUND"
        assert result["passed"] is True


class TestReceiveSideAssertionIsNonCompliant:
    """Ivy's assertion_failed: the tester rejected a message the IUT sent."""

    # The last stdout lines of a BGP update-withdraw run.
    STDOUT = (
        "< show_tcp_accepted\n"
        "< recv_bgp_open_message(0x1,0x2,{})\n"
        'assertion_failed("bgp_fsm.ivy: line 120")\n'
        'assertion_failed("require conn_state(src, dst, conn_inst.existing)'
        ' = bgp_connection_state.open_sent")\n'
    )

    def test_assertion_is_non_compliant_and_its_detail_reaches_error_messages(
        self, tester_analyzer, tmp_path
    ):
        outputs = TestCutOffTesterIsInconclusive()._outputs(tmp_path, self.STDOUT)
        result = tester_analyzer.analyze_outputs_with_data(outputs)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NON_COMPLIANT"
        assert tester["service_status"] == "non_compliant"
        assert len(tester["assertion_failures"]) == 2
        assert tester["assumption_failures"] == []
        assert any(
            m.startswith("Assertion failed at bgp_fsm.ivy: line 120")
            for m in tester["error_messages"]
        )
        assert result["passed"] is False


# ---------------------------------------------------------------------------
# A tester whose own output the grader cannot read
# ---------------------------------------------------------------------------


def _tester_log_folder(tmp_path, stdout="", stderr="", service="ivy_tester"):
    """A service's log folder as a Docker Compose run lays it out.

    The default shape is a BGP update-withdraw rehearsal graded while its
    tester was still compiling: stdout.log and stderr.log were both empty.
    The outputs use the live value shape, output key -> {environment: path}.
    """
    folder = tmp_path / "logs" / service
    (folder / "compile").mkdir(parents=True)
    (folder / "stdout.log").write_text(stdout)
    (folder / "stderr.log").write_text(stderr)
    outputs = {
        f"stdout_{service}": {"DockerComposeEnvironment": str(folder / "stdout.log")},
        f"stderr_{service}": {"DockerComposeEnvironment": str(folder / "stderr.log")},
    }
    return folder, outputs


@pytest.fixture
def tester_analyzer(tmp_path):
    """An analyzer running on the Ivy tester's own manager."""
    analyzer = ConcreteIvyAnalyzer(tmp_path)
    analyzer.service_name = "ivy_tester"
    return analyzer


class TestOwnRowUnknownIsInconclusive:
    """No verdict from the tester's own output: the run did not test the IUT."""

    def test_silent_tester_is_inconclusive_and_not_passed(
        self, tester_analyzer, tmp_path
    ):
        _, outputs = _tester_log_folder(tmp_path)
        result = tester_analyzer.analyze_outputs_with_data(outputs)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["service_status"] == "inconclusive"
        assert tester["execution_successful"] is False
        assert (
            "No confirmation of successful compilation" not in tester["error_messages"]
        )
        assert result["passed"] is False

    def test_text_without_protocol_lines_is_inconclusive(
        self, tester_analyzer, tmp_path
    ):
        _, outputs = _tester_log_folder(
            tmp_path, stdout="Using Z3 API\n", stderr="error: no route\n"
        )
        result = tester_analyzer.analyze_outputs_with_data(outputs)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["service_status"] == "inconclusive"
        assert "error: no route" in tester["error_messages"]

    def test_an_iut_row_with_the_same_output_stays_unknown(
        self, tester_analyzer, tmp_path
    ):
        _, outputs = _tester_log_folder(tmp_path, service="frr_server")
        result = tester_analyzer.analyze_outputs_with_data(outputs)
        assert result["detailed_results"]["frr_server"]["verdict"] == "UNKNOWN"

    def test_without_a_service_name_no_row_is_its_own(self, analyzer, tmp_path):
        _, outputs = _tester_log_folder(tmp_path)
        result = analyzer.analyze_outputs_with_data(outputs)
        assert result["detailed_results"]["ivy_tester"]["verdict"] == "UNKNOWN"


def _write_command_statuses(folder, statuses):
    """Write compile/cmd-N-status.txt files, one exit code per command N."""
    for number, code in statuses.items():
        (folder / "compile" / f"cmd-{number}-status.txt").write_text(f"{code}\n")


def _write_inspect(folder, state, service="ivy_tester", restart_count=None):
    """Write <service>_inspect.json: docker inspect's list of one object.

    Only the State block is kept, with neutral values, and RestartCount, a
    top-level field, when one is given.
    """
    container = {"State": state}
    if restart_count is not None:
        container["RestartCount"] = restart_count
    (folder / f"{service}_inspect.json").write_text(json.dumps([container]))


RUNNING = {"Status": "running", "Running": True, "ExitCode": 0}
EXITED = {"Status": "exited", "Running": False, "ExitCode": 0}


def _tester_row(analyzer, outputs):
    return analyzer.analyze_outputs_with_data(outputs)["detailed_results"]["ivy_tester"]


class TestSilentTesterNamesItsCase:
    """The detail names why the tester printed nothing, from its compile files."""

    def test_graded_mid_compile_says_the_compile_did_not_finish(
        self, tester_analyzer, tmp_path
    ):
        # Commands 1-19 had exited 0; the Ivy compile (command 20) still ran.
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {n: 0 for n in range(1, 20)})
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["compilation_succeeded"] is False
        assert tester["error_messages"] == [
            "The compile did not finish (last command 19 exited 0)"
        ]

    def test_a_non_zero_command_says_the_compile_failed(
        self, tester_analyzer, tmp_path
    ):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {**{n: 0 for n in range(1, 20)}, 20: 1})
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["compilation_succeeded"] is False
        assert tester["error_messages"] == ["The compile failed: command 20 exited 1"]

    def test_a_compiled_tester_that_printed_nothing_says_so(
        self, tester_analyzer, tmp_path
    ):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {n: 0 for n in range(1, 33)})
        (folder / "compile" / "compilation_status.txt").write_text(
            "Compilation succeeded\n"
        )
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["compilation_succeeded"] is True
        assert tester["error_messages"] == [
            "The tester ran but printed nothing the grader reads"
        ]

    def test_a_failed_status_file_alone_says_the_compile_failed(
        self, tester_analyzer, tmp_path
    ):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {1: 0})
        (folder / "compile" / "compilation_status.txt").write_text(
            "Compilation failed with code 2\n"
        )
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["compilation_succeeded"] is False
        assert tester["error_messages"] == [
            "The compile failed: Compilation failed with code 2"
        ]

    def test_commands_are_read_in_numeric_order(self, tester_analyzer, tmp_path):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {2: 2, 9: 0, 10: 1})
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["error_messages"] == ["The compile failed: command 2 exited 2"]

    def test_the_last_command_is_the_highest_number(self, tester_analyzer, tmp_path):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {2: 0, 9: 0, 10: 0})
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["error_messages"] == [
            "The compile did not finish (last command 10 exited 0)"
        ]

    def test_a_later_phase_shows_the_compile_finished(self, tester_analyzer, tmp_path):
        # A BGP UPDATE Announce run's layout: compile/ kept command 1's status
        # only, yet the post-compile phase ran and the test binary was launched.
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {1: 0})
        (folder / "post-compile").mkdir()
        for number in (1, 2, 3):
            (folder / "post-compile" / f"cmd-{number}-status.txt").write_text("0\n")
        _write_inspect(folder, EXITED)
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["compilation_succeeded"] is True
        assert tester["error_messages"] == [
            "The tester ran but printed nothing the grader reads"
        ]

    def test_a_runtime_phase_shows_the_compile_finished(
        self, tester_analyzer, tmp_path
    ):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {1: 0})
        (folder / "runtime").mkdir()
        (folder / "runtime" / "uname_output.log").write_text("x86_64\n")
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["compilation_succeeded"] is True

    def test_an_empty_later_phase_folder_is_not_evidence(
        self, tester_analyzer, tmp_path
    ):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {n: 0 for n in range(1, 20)})
        (folder / "post-compile").mkdir()
        (folder / "runtime").mkdir()
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["compilation_succeeded"] is False
        assert tester["error_messages"] == [
            "The compile did not finish (last command 19 exited 0)"
        ]

    def test_an_iut_row_keeps_its_compile_markers(self, tester_analyzer, tmp_path):
        # Only the tester's own compile files are read; an IUT row's
        # compilation_succeeded still comes from its output.
        folder, outputs = _tester_log_folder(tmp_path, service="frr_server")
        (folder / "compile" / "compilation_status.txt").write_text(
            "Compilation succeeded\n"
        )
        result = tester_analyzer.analyze_outputs_with_data(outputs)
        assert result["detailed_results"]["frr_server"]["compilation_succeeded"] is (
            False
        )


class TestRunningWhenGraded:
    """The tester row records whether its container was running when graded."""

    def test_graded_while_running_says_so_first(self, tester_analyzer, tmp_path):
        # The rehearsal: mid-compile, the container's State read Running.
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {n: 0 for n in range(1, 20)})
        _write_inspect(folder, RUNNING)
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["running_when_graded"] is True
        assert tester["error_messages"] == ["The tester was still running when graded"]

    def test_running_comes_before_a_failed_command(self, tester_analyzer, tmp_path):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {1: 0, 2: 1})
        _write_inspect(folder, RUNNING)
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["error_messages"] == ["The tester was still running when graded"]

    def test_an_exited_tester_is_not_running(self, tester_analyzer, tmp_path):
        folder, outputs = _tester_log_folder(tmp_path)
        _write_command_statuses(folder, {n: 0 for n in range(1, 20)})
        _write_inspect(folder, EXITED)
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["running_when_graded"] is False
        assert tester["error_messages"] == [
            "The compile did not finish (last command 19 exited 0)"
        ]

    def test_the_key_reads_running_not_status(self, tester_analyzer, tmp_path):
        # A restarting container reports Running true under another Status.
        folder, outputs = _tester_log_folder(tmp_path)
        _write_inspect(folder, {"Status": "restarting", "Running": True})
        assert _tester_row(tester_analyzer, outputs)["running_when_graded"] is True

    def test_no_inspect_file_is_null(self, tester_analyzer, tmp_path):
        _, outputs = _tester_log_folder(tmp_path)
        assert _tester_row(tester_analyzer, outputs)["running_when_graded"] is None

    def test_an_unreadable_inspect_file_is_null(self, tester_analyzer, tmp_path):
        folder, outputs = _tester_log_folder(tmp_path)
        (folder / "ivy_tester_inspect.json").write_text("{not json")
        assert _tester_row(tester_analyzer, outputs)["running_when_graded"] is None


# ---------------------------------------------------------------------------
# The tester container's exit checks its own text verdict
# ---------------------------------------------------------------------------

CUT_OFF_STDOUT = "< show_tcp_accepted\n< recv_bgp_open_message(0x1,0x2,{})\n"
PASSED_STDOUT = CUT_OFF_STDOUT + "test_completed\n"
VIOLATION_STDOUT = TestReceiveSideAssertionIsNonCompliant.STDOUT


def _exited(code, oom_killed=False):
    return {
        "Status": "exited",
        "Running": False,
        "OOMKilled": oom_killed,
        "ExitCode": code,
    }


def _graded(analyzer, tmp_path, stdout, state=None, restart_count=None):
    """Grade a compiled tester's run; write its inspect file when given a state."""
    folder, outputs = _tester_log_folder(tmp_path, stdout=stdout)
    (folder / "compile" / "compilation_status.txt").write_text(
        "Compilation succeeded\n"
    )
    if state is not None:
        _write_inspect(folder, state, restart_count=restart_count)
    return analyzer.analyze_outputs_with_data(outputs)


class TestTesterExitChecksAPass:
    """A pass stands only when its container exited 0."""

    def test_a_pass_that_exited_0_passes(self, tester_analyzer, tmp_path):
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT, _exited(0))
        assert result["detailed_results"]["ivy_tester"]["verdict"] == (
            "NO_VIOLATION_FOUND"
        )
        assert result["passed"] is True
        assert result["failures"] == []

    def test_no_inspect_file_leaves_the_pass(self, tester_analyzer, tmp_path):
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NO_VIOLATION_FOUND"
        assert tester["running_when_graded"] is None
        assert result["passed"] is True

    def test_a_pass_still_running_is_inconclusive(self, tester_analyzer, tmp_path):
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT, RUNNING)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["service_status"] == "inconclusive"
        assert tester["error_messages"] == ["The tester was still running when graded"]
        assert result["passed"] is False

    def test_a_running_containers_exit_code_is_not_read(
        self, tester_analyzer, tmp_path
    ):
        # After a restart, ExitCode still holds the previous run's exit.
        state = {"Status": "running", "Running": True, "ExitCode": 139}
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT, state)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["error_messages"][0] == (
            "The tester was still running when graded"
        )

    @pytest.mark.parametrize("code", [1, 2, 127])
    def test_a_pass_that_exited_1_to_127_is_inconclusive(
        self, tester_analyzer, tmp_path, code
    ):
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT, _exited(code))
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["execution_successful"] is False
        assert tester["error_messages"] == [
            f"The tester exited {code} after test_completed"
        ]
        assert result["passed"] is False

    def test_exit_124_names_a_timeout_and_not_which(self, tester_analyzer, tmp_path):
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT, _exited(124))
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert result["failures"][0] == (
            "The tester exited 124 (a timeout) after test_completed"
        )

    @pytest.mark.parametrize(
        "code,detail",
        [
            (128, "The tester exited 128"),
            (137, "The tester exited 137 (signal 9)"),
            (139, "The tester exited 139 (signal 11)"),
            (255, "The tester exited 255"),
        ],
    )
    def test_a_pass_that_exited_128_or_more_is_a_tester_crash(
        self, tester_analyzer, tmp_path, code, detail
    ):
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT, _exited(code))
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "TESTER_CRASH"
        assert tester["service_status"] == "tester_crash"
        assert tester["error_messages"] == [detail]
        assert result["passed"] is False

    def test_an_exit_code_that_is_not_a_number_is_not_read(
        self, tester_analyzer, tmp_path
    ):
        state = {"Status": "exited", "Running": False, "ExitCode": True}
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT, state)
        assert result["passed"] is True

    def test_an_exit_code_without_running_is_not_read(self, tester_analyzer, tmp_path):
        state = {"Status": "exited", "ExitCode": 139}
        result = _graded(tester_analyzer, tmp_path, PASSED_STDOUT, state)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NO_VIOLATION_FOUND"
        assert tester["running_when_graded"] is None
        assert result["passed"] is True


class TestTesterExitOfASignalIsACrash:
    """An exit of 128 or more is a tester crash whatever the text grade."""

    def test_a_cut_off_tester_that_exited_137_is_a_tester_crash(
        self, tester_analyzer, tmp_path
    ):
        result = _graded(tester_analyzer, tmp_path, CUT_OFF_STDOUT, _exited(137))
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "TESTER_CRASH"
        assert tester["error_messages"][0] == "The tester exited 137 (signal 9)"
        # The text grade's own detail follows.
        assert any("test_completed" in m for m in tester["error_messages"][1:])

    def test_a_silent_tester_that_exited_139_keeps_its_case(
        self, tester_analyzer, tmp_path
    ):
        result = _graded(tester_analyzer, tmp_path, "", _exited(139))
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "TESTER_CRASH"
        assert tester["error_messages"] == [
            "The tester exited 139 (signal 11)",
            "The tester ran but printed nothing the grader reads",
        ]

    @pytest.mark.parametrize(
        "state,detail",
        [
            (_exited(139), "The tester exited 139 (signal 11)"),
            (
                _exited(137, oom_killed=True),
                "Docker killed the tester for running out of memory (exit 137)",
            ),
        ],
    )
    @pytest.mark.parametrize(
        "stdout,text_verdict",
        [
            ("connection refused\n", "IUT_CRASH"),
            ("Segmentation fault (core dumped)\n", "TESTER_CRASH"),
        ],
    )
    def test_a_crash_in_the_text_follows_the_exits_detail(
        self, tester_analyzer, tmp_path, stdout, text_verdict, state, detail
    ):
        text_grade = tester_analyzer._determine_ivy_verdict(stdout, "")
        assert text_grade["verdict"] == text_verdict
        result = _graded(tester_analyzer, tmp_path, stdout, state)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "TESTER_CRASH"
        assert text_grade["details"]
        assert tester["error_messages"] == [detail, *text_grade["details"]]
        assert result["passed"] is False

    def test_a_container_that_never_started_is_no_crash(
        self, tester_analyzer, tmp_path
    ):
        # Docker gives it an exit code of 128 or more, but it ran nothing.
        folder, outputs = _tester_log_folder(tmp_path)
        _write_inspect(
            folder,
            {"Status": "created", "Running": False, "Pid": 0, "ExitCode": 128},
        )
        tester = _tester_row(tester_analyzer, outputs)
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["error_messages"] == [
            "The tester printed nothing the grader reads"
        ]

    def test_a_cut_off_tester_that_exited_124_stays_as_graded(
        self, tester_analyzer, tmp_path
    ):
        result = _graded(tester_analyzer, tmp_path, CUT_OFF_STDOUT, _exited(124))
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert len(tester["error_messages"]) == 1
        assert "test_completed" in tester["error_messages"][0]

    @pytest.mark.parametrize("code", [1, 139])
    def test_a_violation_stays_non_compliant(self, tester_analyzer, tmp_path, code):
        result = _graded(tester_analyzer, tmp_path, VIOLATION_STDOUT, _exited(code))
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NON_COMPLIANT"
        assert tester["error_messages"][0].startswith(
            "Assertion failed at bgp_fsm.ivy: line 120"
        )
        assert not any("exited" in m for m in tester["error_messages"])

    def test_an_iut_rows_inspect_file_is_not_read(self, tester_analyzer, tmp_path):
        folder, outputs = _tester_log_folder(tmp_path, stdout=PASSED_STDOUT)
        (folder / "compile" / "compilation_status.txt").write_text(
            "Compilation succeeded\n"
        )
        iut_folder, iut_outputs = _tester_log_folder(
            tmp_path, stdout="Compilation succeeded\n", service="frr_server"
        )
        _write_inspect(iut_folder, _exited(139), service="frr_server")
        result = tester_analyzer.analyze_outputs_with_data({**outputs, **iut_outputs})
        assert result["detailed_results"]["frr_server"]["verdict"] == "UNKNOWN"
        assert result["detailed_results"]["ivy_tester"]["verdict"] == (
            "NO_VIOLATION_FOUND"
        )


class TestTesterOutOfMemoryKill:
    """Docker's out-of-memory kill is a crash, named as an out-of-memory kill."""

    OOM_DETAIL = "Docker killed the tester for running out of memory (exit 137)"

    def test_an_oom_killed_pass_is_a_named_crash(self, tester_analyzer, tmp_path):
        result = _graded(
            tester_analyzer, tmp_path, PASSED_STDOUT, _exited(137, oom_killed=True)
        )
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "TESTER_CRASH"
        assert tester["error_messages"] == [self.OOM_DETAIL]
        assert result["passed"] is False

    def test_an_oom_killed_cut_off_tester_is_a_named_crash(
        self, tester_analyzer, tmp_path
    ):
        result = _graded(
            tester_analyzer, tmp_path, CUT_OFF_STDOUT, _exited(137, oom_killed=True)
        )
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "TESTER_CRASH"
        cut_off = tester_analyzer._determine_ivy_verdict(CUT_OFF_STDOUT, "")
        assert "test_completed" in cut_off["details"][0]
        assert tester["error_messages"] == [self.OOM_DETAIL, *cut_off["details"]]
        assert result["passed"] is False

    def test_the_flag_with_an_exit_below_128_names_the_exit(
        self, tester_analyzer, tmp_path
    ):
        # Docker sets the flag too when the kill hit another of its processes.
        result = _graded(
            tester_analyzer, tmp_path, PASSED_STDOUT, _exited(1, oom_killed=True)
        )
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["error_messages"] == ["The tester exited 1 after test_completed"]

    def test_an_oom_killed_violation_stays_non_compliant(
        self, tester_analyzer, tmp_path
    ):
        result = _graded(
            tester_analyzer, tmp_path, VIOLATION_STDOUT, _exited(137, oom_killed=True)
        )
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NON_COMPLIANT"
        assert not any("Docker killed" in m for m in tester["error_messages"])

    def test_the_flag_with_exit_0_leaves_the_pass(self, tester_analyzer, tmp_path):
        result = _graded(
            tester_analyzer, tmp_path, PASSED_STDOUT, _exited(0, oom_killed=True)
        )
        assert result["passed"] is True


class TestTesterRestartAddsANote:
    """A restarted tester's row names the restarts; the note grades nothing."""

    def test_a_restarted_pass_that_exited_0_passes_with_the_note(
        self, tester_analyzer, tmp_path
    ):
        result = _graded(
            tester_analyzer, tmp_path, PASSED_STDOUT, _exited(0), restart_count=1
        )
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NO_VIOLATION_FOUND"
        assert tester["error_messages"] == [
            "Docker restarted the tester 1 time; the verdict comes from the "
            "last pass that started the test, and the compile log may hold earlier "
            "ones too"
        ]
        assert result["passed"] is True
        assert result["failures"] == []

    def test_the_note_follows_the_verdict_detail(self, tester_analyzer, tmp_path):
        result = _graded(
            tester_analyzer, tmp_path, PASSED_STDOUT, _exited(124), restart_count=2
        )
        assert result["failures"] == [
            "The tester exited 124 (a timeout) after test_completed",
            "Docker restarted the tester 2 times; the verdict comes from the "
            "last pass that started the test, and the compile log may hold earlier "
            "ones too",
        ]

    def test_a_violation_keeps_its_verdict_and_gains_the_note(
        self, tester_analyzer, tmp_path
    ):
        result = _graded(
            tester_analyzer, tmp_path, VIOLATION_STDOUT, _exited(1), restart_count=1
        )
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NON_COMPLIANT"
        assert tester["error_messages"][-1].startswith("Docker restarted the tester")

    def test_no_restart_adds_no_note(self, tester_analyzer, tmp_path):
        result = _graded(
            tester_analyzer, tmp_path, PASSED_STDOUT, _exited(0), restart_count=0
        )
        assert result["detailed_results"]["ivy_tester"]["error_messages"] == []


class TestExecutionNeedsEvidence:
    """A collected test_results file is not evidence that the test ran."""

    def test_a_test_results_key_alone_is_not_execution(self, analyzer):
        assert analyzer._verify_test_execution({"test_results": "{}"}) is False

    def test_a_silent_tester_with_test_results_did_not_execute(
        self, tester_analyzer, tmp_path
    ):
        folder, outputs = _tester_log_folder(tmp_path)
        (folder / "test_results.json").write_text("{}")
        outputs["test_results_ivy_tester"] = {
            "DockerComposeEnvironment": str(folder / "test_results.json")
        }
        assert _tester_row(tester_analyzer, outputs)["test_executed"] is False


# ---------------------------------------------------------------------------
# TIMEOUT status counting
# ---------------------------------------------------------------------------


class TestStatusCounting:
    """ExperimentSummary counts each status."""

    def test_timeout_tests_counted(self, tmp_path):
        """TIMEOUT tests should be counted separately."""
        from panther.core.reporting.status_collector import (
            ExperimentStatus,
            ExperimentSummary,
            FastFailInfo,
            ResourceUsage,
            TestResult,
            TestStatus,
        )

        summary = ExperimentSummary(
            experiment_id="test",
            status=ExperimentStatus.TIMEOUT,
            start_time=None,
            end_time=None,
            duration=None,
            configuration_file=None,
            tests=[
                TestResult(name="t1", status=TestStatus.PASSED, duration=1.0),
                TestResult(name="t2", status=TestStatus.TIMEOUT, duration=30.0),
                TestResult(name="t3", status=TestStatus.INTERRUPTED, duration=5.0),
                TestResult(name="t4", status=TestStatus.UNKNOWN, duration=0.0),
            ],
            fast_fail=FastFailInfo(enabled=False),
            resources=ResourceUsage(),
        )

        assert summary.total_tests == 4
        assert summary.passed_tests == 1
        assert summary.timeout_tests == 1
        assert summary.interrupted_tests == 1
        assert summary.unknown_tests == 1

    def test_to_dict_includes_all_counters(self):
        """to_dict() must include timeout, interrupted, unknown counts."""
        from panther.core.reporting.status_collector import (
            ExperimentStatus,
            ExperimentSummary,
            FastFailInfo,
            ResourceUsage,
            TestResult,
            TestStatus,
        )

        summary = ExperimentSummary(
            experiment_id="test",
            status=ExperimentStatus.COMPLETED,
            start_time=None,
            end_time=None,
            duration=None,
            configuration_file=None,
            tests=[
                TestResult(name="t1", status=TestStatus.PASSED, duration=1.0),
                TestResult(name="t2", status=TestStatus.TIMEOUT, duration=30.0),
            ],
            fast_fail=FastFailInfo(enabled=False),
            resources=ResourceUsage(),
        )

        d = summary.to_dict()
        assert "timeout" in d["tests"]
        assert "interrupted" in d["tests"]
        assert "unknown" in d["tests"]
        assert d["tests"]["timeout"] == 1


# ---------------------------------------------------------------------------
# Experiment status for plugin failures
# ---------------------------------------------------------------------------


class TestExperimentStatusPluginFailure:
    """Empty test_results with a plugin failure -> FAILED."""

    def test_empty_results_with_plugin_failure(self, tmp_path):
        """Empty test_results but log shows plugin validation failed -> FAILED."""
        from panther.core.reporting.status_collector import (
            ExperimentStatus,
            StatusCollector,
        )

        experiment_dir = tmp_path / "experiment"
        experiment_dir.mkdir()

        (experiment_dir / "experiment.log").write_text(
            "2026-02-17 18:00:00 INFO Starting experiment\n"
            "2026-02-17 18:00:05 ERROR Plugin Validation Failed: missing config\n"
            "2026-02-17 18:00:06 INFO Experiment terminated\n"
        )

        collector = StatusCollector(experiment_dir)
        summary = collector.collect_experiment_summary()
        assert summary.status == ExperimentStatus.FAILED

    def test_empty_results_no_failure_indicators(self, tmp_path):
        """Empty test_results and no failure indicators -> UNKNOWN."""
        from panther.core.reporting.status_collector import (
            ExperimentStatus,
            StatusCollector,
        )

        experiment_dir = tmp_path / "experiment"
        experiment_dir.mkdir()

        (experiment_dir / "experiment.log").write_text(
            "2026-02-17 18:00:00 INFO Starting experiment\n"
            "2026-02-17 18:00:01 INFO Configuration loaded\n"
        )

        collector = StatusCollector(experiment_dir)
        summary = collector.collect_experiment_summary()
        assert summary.status == ExperimentStatus.UNKNOWN


# ---------------------------------------------------------------------------
# A tester stopped by its own generator guard
# ---------------------------------------------------------------------------


class TestFailedGeneratorGuardIsInconclusive:
    """A run whose only failure is the tester's own generator guard.

    The lines are a real FRR run of a BGP probe test: Ivy printed
    the failure on stdout and, on stderr, that the tester was generating.
    """

    STDOUT = (
        "> bgp_open_message_event(0xac120003,0xac120002,{pversion:0x4})\n"
        'assumption_failed("bgp_speaker_test_generator_guard_probe.ivy: line 48")\n'
        'assumption_failed("require ok;")\n'
    )
    STDERR = (
        '"require ok;"\n'
        "bgp_speaker_test_generator_guard_probe.ivy: line 48:"
        " error: assumption failed\n"
        "is_LineInFinalizeAction: 0\n"
        "is_generating: 1\n"
    )

    def test_guard_is_inconclusive_and_its_detail_reaches_error_messages(
        self, tester_analyzer, tmp_path
    ):
        _, outputs = _tester_log_folder(tmp_path, self.STDOUT, self.STDERR)
        result = tester_analyzer.analyze_outputs_with_data(outputs)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "INCONCLUSIVE"
        assert tester["service_status"] == "inconclusive"
        assert tester["execution_successful"] is False
        assert any(
            m.startswith(
                "Assumption failed at bgp_speaker_test_generator_guard_probe.ivy:"
                " line 48: require ok; -- a tester generator guard failed"
            )
            for m in tester["error_messages"]
        )
        assert result["passed"] is False

    def test_the_same_failure_while_checking_the_iut_is_non_compliant(
        self, tester_analyzer, tmp_path
    ):
        stderr = self.STDERR.replace("is_generating: 1", "is_generating: 0")
        _, outputs = _tester_log_folder(tmp_path, self.STDOUT, stderr)
        result = tester_analyzer.analyze_outputs_with_data(outputs)
        tester = result["detailed_results"]["ivy_tester"]
        assert tester["verdict"] == "NON_COMPLIANT"
        assert tester["service_status"] == "non_compliant"


# ---------------------------------------------------------------------------
# Only the tester's own row is graded by its text
# ---------------------------------------------------------------------------


class TestAnIutRowIsNotGradedByItsText:
    """An IUT's crash words and SIGTERM banner never fail a passing tester."""

    RUNTIME_START = "=== Starting RUNTIME phase ===\n"
    # What folly prints when the IUT process receives the teardown's SIGTERM.
    FOLLY_SIGTERM_BANNER = (
        "*** Aborted at 1796200426 (Unix time, try 'date -d @1796200426') ***\n"
        "*** Signal 15 (SIGTERM) (0x2a0) received by PID 681 (code: user),"
        " stack trace: ***\n"
    )

    def test_an_iut_banner_and_crash_word_leave_its_row_unknown(
        self, tester_analyzer, tmp_path
    ):
        _, iut = _tester_log_folder(
            tmp_path,
            stdout=self.RUNTIME_START + "Echo server started\n",
            stderr=(
                self.RUNTIME_START + self.FOLLY_SIGTERM_BANNER + "Segmentation fault\n"
            ),
            service="mvfst_server",
        )
        _, tester = _tester_log_folder(
            tmp_path,
            stdout=self.RUNTIME_START + "< show_tcp_accepted\ntest_completed\n",
            stderr=self.RUNTIME_START,
        )
        result = tester_analyzer.analyze_outputs_with_data({**iut, **tester})
        row = result["detailed_results"]["mvfst_server"]
        assert row["verdict"] == "UNKNOWN"
        assert row["assumption_failures"] == []
        assert row["assertion_failures"] == []
        assert result["detailed_results"]["ivy_tester"]["verdict"] == (
            "NO_VIOLATION_FOUND"
        )
        assert result["passed"] is True

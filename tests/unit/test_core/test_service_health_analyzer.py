"""Tests for panther.core.outputs.service_health_analyzer."""

from unittest.mock import Mock

import pytest

from panther.core.outputs.service_health_analyzer import (
    STANDARD_PHASES,
    ServiceHealth,
    ServiceHealthAnalyzer,
)


@pytest.fixture
def analyzer():
    return ServiceHealthAnalyzer()


@pytest.fixture
def service_log_dir(tmp_path):
    """Create a realistic service log directory structure."""
    log_dir = tmp_path / "picoquic"
    for phase in STANDARD_PHASES:
        (log_dir / phase).mkdir(parents=True)
    return log_dir


class TestServiceHealth:
    """Tests for the ServiceHealth dataclass."""

    def test_healthy_status(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="iut",
            phases_completed={"runtime": True},
        )
        assert h.status == "healthy"

    def test_failed_on_crash(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="iut",
            phases_completed={"runtime": True},
            crashed=True,
        )
        assert h.status == "failed"

    def test_failed_on_nonzero_exit(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="iut",
            phases_completed={"runtime": True},
            exit_code=1,
        )
        assert h.status == "failed"

    def test_degraded_on_stderr_errors(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="iut",
            phases_completed={"runtime": True},
            stderr_errors=["ERROR: something"],
        )
        assert h.status == "degraded"

    def test_unknown_when_no_phases(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="iut",
            phases_completed={"runtime": False, "compile": False},
        )
        assert h.status == "unknown"

    def test_output_completeness(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="iut",
            output_files_found=3,
            output_files_expected=6,
        )
        assert h.output_completeness == 0.5

    def test_output_completeness_zero_expected(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="iut",
            output_files_found=0,
            output_files_expected=0,
        )
        assert h.output_completeness == 0.0

    def test_failed_on_compilation_failure(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="tester",
            phases_completed={"compile": True, "runtime": True},
            compilation_succeeded=False,
        )
        assert h.status == "failed"

    def test_to_dict_includes_derived_fields(self):
        h = ServiceHealth(
            service_name="svc",
            service_type="iut",
            phases_completed={"runtime": True},
        )
        d = h.to_dict()
        assert d["status"] == "healthy"
        assert "output_completeness" in d


class TestServiceHealthAnalyzer:
    """Tests for the ServiceHealthAnalyzer class."""

    def test_nonexistent_log_dir(self, analyzer, tmp_path):
        result = analyzer.analyze_service("svc", "iut", tmp_path / "nonexistent")
        assert result.service_name == "svc"
        assert result.status == "unknown"

    def test_empty_phases(self, analyzer, service_log_dir):
        result = analyzer.analyze_service("svc", "iut", service_log_dir)
        # All phase dirs exist but are empty
        assert all(not v for v in result.phases_completed.values())
        assert result.compilation_succeeded  # No compile errors = success

    def test_phase_completeness_with_files(self, analyzer, service_log_dir):
        (service_log_dir / "runtime" / "stdout.log").write_text("output")
        (service_log_dir / "compile" / "stdout.log").write_text("compiling...")

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert result.phases_completed["runtime"] is True
        assert result.phases_completed["compile"] is True
        assert result.phases_completed["pre-compile"] is False
        assert result.phases_completed["test"] is False

    def test_empty_pre_created_logs_complete_no_phase(self, analyzer, service_log_dir):
        """The entrypoint's empty stdout.log and stderr.log are not output."""
        for phase in STANDARD_PHASES:
            (service_log_dir / phase / "stdout.log").write_text("")
            (service_log_dir / phase / "stderr.log").write_text("")

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert result.phases_completed == {phase: False for phase in STANDARD_PHASES}
        assert result.status == "unknown"

    def test_a_command_status_file_completes_its_phase(self, analyzer, service_log_dir):
        """A phase whose command wrote its status file is complete."""
        (service_log_dir / "runtime" / "cmd-1-status.txt").write_text("")
        (service_log_dir / "runtime" / "stdout.log").write_text("")

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert result.phases_completed["runtime"] is True
        assert result.phases_completed["compile"] is False

    def test_compilation_failure_detected(self, analyzer, service_log_dir):
        (service_log_dir / "compile" / "stderr.log").write_text(
            "fatal error: file.h: No such file or directory\n"
            "compilation terminated.\n"
        )
        result = analyzer.analyze_service("svc", "iut", service_log_dir)
        assert result.compilation_succeeded is False

    def test_exit_code_extraction(self, analyzer, service_log_dir):
        (service_log_dir / "runtime" / "stdout.log").write_text(
            "Server started\nexit code: 42\n"
        )
        result = analyzer.analyze_service("svc", "iut", service_log_dir)
        assert result.exit_code == 42
        assert result.status == "failed"

    def test_crash_detection_sigsegv(self, analyzer, service_log_dir):
        (service_log_dir / "runtime" / "stderr.log").write_text(
            "Segmentation fault (core dumped)\n"
        )
        result = analyzer.analyze_service("svc", "iut", service_log_dir)
        assert result.crashed is True
        assert result.status == "failed"

    def test_stderr_errors_collected(self, analyzer, service_log_dir):
        (service_log_dir / "runtime" / "stderr.log").write_text(
            "INFO: Starting server\n"
            "ERROR: Connection refused\n"
            "INFO: Shutting down\n"
        )
        result = analyzer.analyze_service("svc", "iut", service_log_dir)
        assert len(result.stderr_errors) >= 1
        assert any("Connection refused" in e for e in result.stderr_errors)

    def test_log_size_calculation(self, analyzer, service_log_dir):
        content = "x" * 1000
        (service_log_dir / "runtime" / "stdout.log").write_text(content)
        (service_log_dir / "runtime" / "stderr.log").write_text(content)

        result = analyzer.analyze_service("svc", "iut", service_log_dir)
        assert result.log_size_bytes >= 2000

    def test_output_patterns_check(self, analyzer, service_log_dir):
        (service_log_dir / "runtime" / "trace.pcap").write_bytes(b"\x00")
        patterns = [("pcap", "*.pcap"), ("qlog", "*.qlog"), ("keys", "*keys.log")]

        result = analyzer.analyze_service("svc", "iut", service_log_dir, patterns)
        assert result.output_files_found == 1
        assert result.output_files_expected == 3
        assert result.has_output_artifacts is True

    def test_analyze_all_services(self, analyzer, tmp_path):
        # Create mock service managers
        sm1 = Mock()
        sm1.service_name = "server"
        sm1.get_output_patterns.return_value = []

        sm2 = Mock()
        sm2.service_name = "client"
        sm2.get_output_patterns.return_value = []

        # Create log dirs
        for name in ("server", "client"):
            log = tmp_path / name
            for phase in STANDARD_PHASES:
                (log / phase).mkdir(parents=True)
            (log / "runtime" / "stdout.log").write_text("ok")

        def get_log_dir(name):
            return tmp_path / name

        results = analyzer.analyze_all_services([sm1, sm2], get_log_dir)
        assert len(results) == 2
        assert results[0].service_name == "server"
        assert results[1].service_name == "client"

    def test_compilation_failure_from_stdout_exit_code(self, analyzer, service_log_dir):
        """Detect compilation failure from exit code in stdout.log."""
        (service_log_dir / "compile" / "stderr.log").write_text(
            "++ cd /some/path\n++ echo /usr/bin\n"
        )
        (service_log_dir / "compile" / "stdout.log").write_text(
            "[2026-03-09 18:08:33] Command 23 completed with exit code: 0\n"
            "[2026-03-09 18:08:46] Command 24 completed with exit code: 1\n"
        )
        result = analyzer.analyze_service("svc", "tester", service_log_dir)
        assert result.compilation_succeeded is False

    def test_compilation_failure_from_status_file(self, analyzer, service_log_dir):
        """Detect compilation failure from compilation_status.txt."""
        (service_log_dir / "compile" / "stderr.log").write_text("")
        (service_log_dir / "compile" / "stdout.log").write_text("ok")
        (service_log_dir / "compile" / "compilation_status.txt").write_text(
            "Compilation failed with code 1"
        )
        result = analyzer.analyze_service("svc", "tester", service_log_dir)
        assert result.compilation_succeeded is False

    def test_compilation_success_from_status_file(self, analyzer, service_log_dir):
        """Confirm compilation success from compilation_status.txt."""
        (service_log_dir / "compile" / "stderr.log").write_text("")
        (service_log_dir / "compile" / "stdout.log").write_text("ok")
        (service_log_dir / "compile" / "compilation_status.txt").write_text(
            "Compilation succeeded"
        )
        result = analyzer.analyze_service("svc", "tester", service_log_dir)
        assert result.compilation_succeeded is True

    def test_compilation_failure_no_stderr_errors_but_exit_code(
        self, analyzer, service_log_dir
    ):
        """Even if stderr has no known error patterns, nonzero exit code = failure."""
        (service_log_dir / "compile" / "stderr.log").write_text(
            "++ some bash trace output\n++ more trace\n"
        )
        (service_log_dir / "compile" / "stdout.log").write_text(
            "[2026-03-09 18:08:46] Command 24 completed with exit code: 1\n"
        )
        result = analyzer.analyze_service("svc", "tester", service_log_dir)
        assert result.compilation_succeeded is False
        assert result.status == "failed"

    def test_healthy_service_full(self, analyzer, service_log_dir):
        """A service with runtime output and no errors is healthy."""
        (service_log_dir / "compile" / "stdout.log").write_text("Build successful")
        (service_log_dir / "runtime" / "stdout.log").write_text("Server running")

        result = analyzer.analyze_service("svc", "iut", service_log_dir)
        assert result.status == "healthy"
        assert result.compilation_succeeded
        assert result.exit_code is None
        assert not result.crashed


def entrypoint_log(log_dir, *messages):
    """Write what the service svc's entrypoint logged, one line per message."""
    lines = [f"[2026-01-02 03:04:05] {message}\n" for message in messages]
    (log_dir / "svc_entrypoint.log").write_text("".join(lines), encoding="utf-8")


START = "Current working directory: /app"
RUNS = "Running command: ./server -p 4443"
POST_RUN = "Executing post-run commands..."
LDD_FAILED = "ERROR: ldd command failed, exiting"
NOT_FOUND = "ERROR: Command not found"
NOT_STARTED = "The run command had not started when the outputs were read"


class TestServiceThatDidNotRun:
    """Tests of the grade read from the Docker Compose entrypoint's log."""

    @pytest.mark.parametrize(
        ("messages", "reason"),
        [
            # The last attempt's failure counts, not an earlier one's
            (
                [
                    START,
                    "ERROR: Service 'svc' has nothing to run: no command ran",
                    POST_RUN,
                    START,
                    LDD_FAILED,
                ],
                "ldd command failed, exiting",
            ),
            # An attempt still under way leaves the one before it to say why
            (
                [START, LDD_FAILED, START, "Phase directories created"],
                "ldd command failed, exiting",
            ),
            # ... but not an attempt further back
            ([START, LDD_FAILED, START, "Compiling", START, "Compiling"], NOT_STARTED),
            ([START, "WARNING: hostname -i failed (exit 1): x"], NOT_STARTED),
            # A status a phase command reported is not the failure that ended it
            (
                [
                    START,
                    "Command 1 in phase PRE_RUN exited with status 0: Command 1",
                    "ERROR: Function wait_peer not defined",
                ],
                "Function wait_peer not defined",
            ),
        ],
    )
    def test_the_reason_is_the_failure_that_ended_the_last_attempt(
        self, analyzer, service_log_dir, messages, reason
    ):
        (service_log_dir / "runtime" / "current_dir_during_exec.log").write_text("/\n")
        entrypoint_log(service_log_dir, *messages)

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert (result.status, result.not_run_reason) == ("failed", reason)
        assert result.error_summary == reason
        assert result.phases_completed["runtime"] is False

    def test_the_ldd_reason_skips_the_shells_trace(self, analyzer, service_log_dir):
        entrypoint_log(service_log_dir, START, LDD_FAILED)
        (service_log_dir / "runtime" / "ldd_error.log").write_text(
            "+ ldd ./server\n\n\tnot a dynamic executable\nmore\n"
        )

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert result.not_run_reason == "ldd command failed: not a dynamic executable"

    def test_an_exit_code_of_0_also_says_that_the_entrypoint_ended(
        self, analyzer, service_log_dir
    ):
        entrypoint_log(service_log_dir, START)

        result = analyzer.analyze_service(
            "svc", "iut", service_log_dir, container_exit_code=0
        )

        assert (result.status, result.not_run_reason) == (
            "failed",
            "The entrypoint ended with exit code 0 before it started the run command",
        )

    def test_a_byte_that_is_not_utf8_in_the_entrypoint_log_is_replaced(
        self, analyzer, service_log_dir
    ):
        (service_log_dir / "svc_entrypoint.log").write_bytes(
            b"[2026-01-02 03:04:05] Current working directory: /app\n"
            b"[2026-01-02 03:04:06] Failed to change to directory: /caf\xff\n"
        )

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert (result.status, result.not_run_reason) == (
            "failed",
            "Failed to change to directory: /caf\ufffd",
        )

    def test_a_byte_that_is_not_utf8_in_the_ldd_error_is_replaced(
        self, analyzer, service_log_dir
    ):
        entrypoint_log(service_log_dir, START, LDD_FAILED)
        (service_log_dir / "runtime" / "ldd_error.log").write_bytes(
            b"ldd: ./caf\xff: No such file or directory\n"
        )

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert (result.status, result.not_run_reason) == (
            "failed",
            "ldd command failed: ldd: ./caf\ufffd: No such file or directory",
        )

    @pytest.mark.parametrize(
        "messages",
        [
            [START, RUNS],
            # A post-run command that is not found says nothing about the program
            [START, RUNS, POST_RUN, NOT_FOUND],
            # Not found once, then up
            [START, RUNS, NOT_FOUND, POST_RUN, START, RUNS],
            # A loop whose program ran once is not one that never ran
            [START, RUNS, POST_RUN, START, LDD_FAILED],
        ],
    )
    def test_a_program_that_ran_is_not_failed_by_the_entrypoints_log(
        self, analyzer, service_log_dir, messages
    ):
        (service_log_dir / "runtime" / "stdout.log").write_text("ok")
        entrypoint_log(service_log_dir, *messages)

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert (result.status, result.not_run_reason) == ("healthy", None)
        assert result.phases_completed["runtime"] is True

    def test_the_container_code_does_not_replace_the_programs(
        self, analyzer, service_log_dir
    ):
        (service_log_dir / "runtime" / "stdout.log").write_text("ok")
        entrypoint_log(service_log_dir, START, RUNS, POST_RUN)

        result = analyzer.analyze_service(
            "svc", "iut", service_log_dir, restart_count=0, container_exit_code=127
        )

        assert (result.status, result.exit_code) == ("healthy", 0)

    def test_an_entrypoint_log_that_is_no_file_is_not_read(
        self, analyzer, service_log_dir
    ):
        (service_log_dir / "runtime" / "stdout.log").write_text("ok")
        (service_log_dir / "svc_entrypoint.log").mkdir()

        result = analyzer.analyze_service("svc", "iut", service_log_dir)

        assert result.status == "healthy"


class TestRestartedService:
    """Tests of the grade of a service Docker restarted."""

    @pytest.mark.parametrize(
        ("logged", "container_exit_code", "status", "exit_code", "reason"),
        [
            ("ok", None, "degraded", None, ""),
            ("ok", 0, "degraded", 0, ""),
            (
                "ok",
                139,
                "failed",
                139,
                "The container ended with exit code 139 (signal 11, SIGSEGV); ",
            ),
            # A restart never lifts what the logs alone make failed
            ("exit code: 5", 0, "failed", 5, ""),
            ("exit code: 5", None, "failed", 5, ""),
            (
                "exit code: 5",
                3,
                "failed",
                3,
                "The container ended with exit code 3; ",
            ),
        ],
    )
    def test_the_grade_follows_the_containers_last_exit_code(
        self,
        analyzer,
        service_log_dir,
        logged,
        container_exit_code,
        status,
        exit_code,
        reason,
    ):
        (service_log_dir / "runtime" / "stdout.log").write_text(logged)

        result = analyzer.analyze_service(
            "svc",
            "iut",
            service_log_dir,
            restart_count=2,
            container_exit_code=container_exit_code,
        )

        assert (result.status, result.exit_code) == (status, exit_code)
        assert result.error_summary == f"{reason}Docker restarted it 2 times"
        assert result.to_dict()["restart_count"] == 2

    def test_the_summary_keeps_the_count_beside_a_long_reason(
        self, analyzer, service_log_dir
    ):
        entrypoint_log(
            service_log_dir, START, f"Failed to change to directory: /{'d' * 300}"
        )
        (service_log_dir / "runtime" / "stderr.log").write_text("ERROR: boom\n")

        result = analyzer.analyze_service(
            "svc", "iut", service_log_dir, restart_count=21
        )

        assert len(result.error_summary) == 200
        assert result.error_summary.endswith("ddd; Docker restarted it 21 times")

    def test_the_summary_ends_with_the_first_error(self, analyzer, service_log_dir):
        entrypoint_log(service_log_dir, START, RUNS, NOT_FOUND, POST_RUN)
        (service_log_dir / "runtime" / "stderr.log").write_text(
            "ERROR: boom\nERROR: again\n"
        )

        result = analyzer.analyze_service(
            "svc", "iut", service_log_dir, restart_count=1
        )

        assert result.error_summary == (
            "Command not found; Docker restarted it 1 time; ERROR: boom"
        )

    @pytest.mark.parametrize(
        ("count", "code", "status"),
        [
            (3, 0, "degraded"),
            (True, 0, "healthy"),
            ("3", 0, "healthy"),
            (0, 1, "failed"),
            (0, True, "healthy"),
            (0, "1", "healthy"),
        ],
    )
    def test_the_managers_container_state_is_read_when_it_is_a_number(
        self, analyzer, service_log_dir, count, code, status
    ):
        (service_log_dir / "runtime" / "stdout.log").write_text("ok")
        manager = Mock(
            service_name="svc",
            container_restart_count=count,
            container_last_exit_code=code,
        )
        manager.get_output_patterns.return_value = []

        (result,) = analyzer.analyze_all_services([manager], lambda _: service_log_dir)

        assert result.status == status


class TestBashTraceFiltering:
    """Tests that bash set -x trace lines are not treated as errors."""

    def test_bash_trace_lines_not_treated_as_errors(self, analyzer, tmp_path):
        """Bash set -x trace lines (+ command ...) should not be detected as errors."""
        log_dir = tmp_path / "ivy_server"
        runtime_dir = log_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        (runtime_dir / "stderr.log").write_text(
            "+ timeout 200 ./build/quic_client_test_max seed=0 the_cid=1\n"
            "+ /usr/bin/strace -o /app/logs/trace.log -tt -yy -f"
            " -e trace=all -- timeout 200 ./build/quic_client_test_max\n"
            "some normal output\n"
        )
        compile_dir = log_dir / "compile"
        compile_dir.mkdir(parents=True)
        (compile_dir / "stderr.log").write_text("")

        health = analyzer.analyze_service("ivy_server", "tester", log_dir)
        assert health.status == "healthy", f"Expected healthy but got {health.status}"
        assert (
            health.stderr_errors == []
        ), f"Expected no errors but got {health.stderr_errors}"

    def test_actual_timeout_detected_as_error(self, analyzer, tmp_path):
        """Real timeout errors should still be detected."""
        log_dir = tmp_path / "service"
        runtime_dir = log_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        (runtime_dir / "stderr.log").write_text("Process timed out after 200 seconds\n")
        compile_dir = log_dir / "compile"
        compile_dir.mkdir(parents=True)
        (compile_dir / "stderr.log").write_text("")

        health = analyzer.analyze_service("service", "iut", log_dir)
        assert health.status == "degraded"
        assert len(health.stderr_errors) > 0

    def test_nested_bash_trace_filtered(self, analyzer, tmp_path):
        """Nested bash traces (++ prefix) should also be filtered."""
        log_dir = tmp_path / "service"
        runtime_dir = log_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        (runtime_dir / "stderr.log").write_text(
            "++ timeout 100 ./some_binary\n" "++ killed -9 some_process\n"
        )
        compile_dir = log_dir / "compile"
        compile_dir.mkdir(parents=True)
        (compile_dir / "stderr.log").write_text("")

        health = analyzer.analyze_service("service", "iut", log_dir)
        assert health.stderr_errors == []


class TestServiceHealthDeduplication:
    """Tests for deduplication of service health entries."""

    def test_dedup_keeps_result_with_most_data(self):
        from panther.core.outputs.service_health_analyzer import ServiceHealth

        # Simulate two results for the same service from different environments
        empty_result = ServiceHealth(
            service_name="ivy_client",
            service_type="tester",
            phases_completed={},
            log_size_bytes=0,
        )
        real_result = ServiceHealth(
            service_name="ivy_client",
            service_type="tester",
            phases_completed={"compile": True, "runtime": True},
            log_size_bytes=283233,
            compilation_succeeded=False,
        )

        # Dedup function should keep the one with more data
        results = [empty_result, real_result]
        seen = {}
        for h in results:
            if (
                h.service_name not in seen
                or h.log_size_bytes > seen[h.service_name].log_size_bytes
            ):
                seen[h.service_name] = h
        deduplicated = list(seen.values())

        assert len(deduplicated) == 1
        assert deduplicated[0].log_size_bytes == 283233
        assert deduplicated[0].compilation_succeeded is False

    def test_dedup_two_different_services_kept(self):
        from panther.core.outputs.service_health_analyzer import ServiceHealth

        h1 = ServiceHealth(service_name="ivy_client", service_type="tester")
        h2 = ServiceHealth(service_name="picoquic_server", service_type="iut")

        results = [h1, h2]
        seen = {}
        for h in results:
            if (
                h.service_name not in seen
                or h.log_size_bytes > seen[h.service_name].log_size_bytes
            ):
                seen[h.service_name] = h
        deduplicated = list(seen.values())

        assert len(deduplicated) == 2

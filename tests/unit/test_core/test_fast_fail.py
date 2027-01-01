#!/usr/bin/env python3.10
"""Tests for the FastFailHandler using the real implementation.

Tests exercise the real FastFailHandler from
panther.core.exceptions.fast_fail, including error handling with
severity levels, cascade detection, error pattern analysis,
critical error checks, and history management. The detection, the summary and
the risk of a cascade count the same recent errors. The handler keeps a copy of
each error, with the error's class, arguments and attributes but none of the
frames it was raised through and none of the errors it was raised from or
during; what it raises is the error it was given. A failed Buildx build's kept
error so keeps no frame of the build, and a timed-out build's error chains a
timeout that keeps none of the build's output.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from datetime import datetime, timedelta
from unittest.mock import patch

import docker.errors
import pytest

from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import (
    CertificateException,
    ConfigurationException,
    CriticalAssertionException,
    DependencyException,
    DockerBuildException,
    DockerComposeException,
    ErrorCascadeException,
    ErrorCategory,
    ErrorSeverity,
    FastFailHandler,
    IvyCompilationException,
    NetworkSetupException,
    PantherException,
    PluginLoadException,
    PortConflictException,
    ResourceExhaustionException,
    ServiceStartException,
    TimeoutCascadeException,
)

pytestmark = [pytest.mark.fast_fail]


def _fields(error):
    """Return what the handler's copy of an error shares with the error.

    Args:
        error: An error, or the handler's copy of it.

    Returns:
        Its class, its arguments and its attributes (severity, category,
        context and timestamp).
    """
    return type(error), error.args, vars(error)


def _kept_frames(error):
    """Return every frame an error keeps, through its tracebacks and its chain.

    The errors it was raised from or during are followed too: an error keeps
    them, and their frames, as well.

    Args:
        error: An error.

    Returns:
        The frames, error by error.
    """
    frames = []
    seen = set()
    pending = [error]
    while pending:
        error = pending.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        traceback = error.__traceback__
        while traceback is not None:
            frames.append(traceback.tb_frame)
            traceback = traceback.tb_next
        pending.extend([error.__cause__, error.__context__])
    return frames


# ---------------------------------------------------------------------------
# PantherException hierarchy tests
# ---------------------------------------------------------------------------


class TestPantherException:
    """Test base PantherException and its attributes."""

    def test_basic_initialization(self):
        """PantherException stores severity, category, timestamp, and context."""
        exc = PantherException(
            "something broke",
            ErrorSeverity.MEDIUM,
            ErrorCategory.COMMAND_EXECUTION,
        )
        assert str(exc) == "something broke"
        assert exc.severity == ErrorSeverity.MEDIUM
        assert exc.category == ErrorCategory.COMMAND_EXECUTION
        assert isinstance(exc.timestamp, datetime)
        assert exc.context == {}

    def test_initialization_with_context(self):
        """PantherException stores arbitrary context dict."""
        ctx = {"host": "localhost", "port": 443}
        exc = PantherException(
            "details", ErrorSeverity.LOW, ErrorCategory.NETWORK_SETUP, context=ctx
        )
        assert exc.context == ctx

    def test_should_terminate_critical(self):
        """CRITICAL severity causes should_terminate to return True."""
        exc = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        assert exc.should_terminate() is True

    def test_should_terminate_non_critical(self):
        """Non-CRITICAL severities do not cause termination."""
        for sev in (ErrorSeverity.HIGH, ErrorSeverity.MEDIUM, ErrorSeverity.LOW):
            exc = PantherException("warn", sev, ErrorCategory.COMMAND_EXECUTION)
            assert exc.should_terminate() is False


class TestExceptionSubclasses:
    """Verify each PantherException subclass sets correct severity/category."""

    def test_docker_build_exception(self):
        exc = DockerBuildException("build fail", "myimg", "Dockerfile", "error log")
        assert exc.severity == ErrorSeverity.CRITICAL
        assert exc.category == ErrorCategory.DOCKER_BUILD
        assert exc.context["image_name"] == "myimg"
        assert exc.context["dockerfile"] == "Dockerfile"
        assert exc.context["build_error"] == "error log"

    def test_plugin_load_exception_default_severity(self):
        exc = PluginLoadException("load fail", "myplugin", "service")
        assert exc.severity == ErrorSeverity.HIGH
        assert exc.category == ErrorCategory.PLUGIN_LOAD
        assert exc.context["plugin_name"] == "myplugin"

    def test_plugin_load_exception_custom_severity(self):
        exc = PluginLoadException("warn", "p", "t", severity=ErrorSeverity.LOW)
        assert exc.severity == ErrorSeverity.LOW

    def test_service_start_exception(self):
        exc = ServiceStartException("start fail", "picoquic")
        assert exc.severity == ErrorSeverity.HIGH
        assert exc.category == ErrorCategory.SERVICE_START
        assert exc.context["service_name"] == "picoquic"

    def test_docker_compose_exception(self):
        exc = DockerComposeException("compose fail", "up -d", 1, "out", "err")
        assert exc.severity == ErrorSeverity.CRITICAL
        assert exc.category == ErrorCategory.DOCKER_RUNTIME
        assert exc.context["returncode"] == 1
        # stdout/stderr truncated to 500 chars
        assert exc.context["stdout"] == "out"
        assert exc.context["stderr"] == "err"

    def test_network_setup_exception(self):
        exc = NetworkSetupException("net fail", "bridge", "no interface")
        assert exc.severity == ErrorSeverity.CRITICAL
        assert exc.category == ErrorCategory.NETWORK_SETUP

    def test_port_conflict_exception(self):
        exc = PortConflictException("port taken", 8080, "webserver")
        assert exc.severity == ErrorSeverity.HIGH
        assert exc.category == ErrorCategory.NETWORK_SETUP
        assert exc.context == {"port": 8080, "service": "webserver"}

    def test_port_conflict_exception_keeps_the_protocol_it_is_given(self):
        exc = PortConflictException("port taken", 8080, "webserver", "udp")
        assert exc.context == {
            "port": 8080,
            "service": "webserver",
            "protocol": "udp",
        }

    def test_ivy_compilation_exception(self):
        exc = IvyCompilationException("compile fail", "test_quic", "error", 2)
        assert exc.severity == ErrorSeverity.CRITICAL
        assert exc.category == ErrorCategory.TEST_FRAMEWORK

    def test_resource_exhaustion_exception(self):
        exc = ResourceExhaustionException("no space", "disk", 100.0, 500.0)
        assert exc.severity == ErrorSeverity.CRITICAL
        assert exc.category == ErrorCategory.RESOURCE

    def test_certificate_exception(self):
        exc = CertificateException("cert fail", "/certs/ca.pem", "expired")
        assert exc.severity == ErrorSeverity.CRITICAL
        assert exc.category == ErrorCategory.SECURITY

    def test_configuration_exception(self):
        exc = ConfigurationException("bad config", "exp.yaml", "timeout", "negative")
        assert exc.severity == ErrorSeverity.HIGH
        assert exc.category == ErrorCategory.CONFIGURATION

    def test_timeout_cascade_exception(self):
        exc = TimeoutCascadeException("timeouts", 5, ["svc1", "svc2"])
        assert exc.severity == ErrorSeverity.HIGH
        assert exc.category == ErrorCategory.CASCADE

    def test_critical_assertion_exception(self):
        exc = CriticalAssertionException("assert fail", "equals", 42, 99)
        assert exc.severity == ErrorSeverity.HIGH
        assert exc.category == ErrorCategory.TEST_EXECUTION
        assert exc.context["expected"] == "42"
        assert exc.context["actual"] == "99"

    def test_dependency_exception(self):
        exc = DependencyException("dep fail", "numpy", "1.24", "1.20")
        assert exc.severity == ErrorSeverity.HIGH
        assert exc.category == ErrorCategory.DEPENDENCY
        assert exc.context["found_version"] == "1.20"

    def test_dependency_exception_not_found(self):
        exc = DependencyException("dep missing", "z3", "4.0")
        assert exc.context["found_version"] == "not found"

    def test_error_cascade_exception(self):
        exc = ErrorCascadeException("cascade", "timeout", 5, 3)
        assert exc.severity == ErrorSeverity.HIGH
        assert exc.category == ErrorCategory.CASCADE
        assert exc.context["error_count"] == 5
        assert exc.context["threshold"] == 3


# ---------------------------------------------------------------------------
# FastFailHandler tests
# ---------------------------------------------------------------------------


class TestFastFailHandlerInit:
    """Test FastFailHandler initialization and basic state."""

    def test_default_initialization(self, real_fast_fail_handler):
        """Handler starts with clean state and enabled."""
        h = real_fast_fail_handler
        assert h.enabled is True
        assert h.error_count == 0
        assert h.critical_error is None
        assert h.error_history == []
        assert isinstance(h.logger, logging.Logger)

    def test_disabled_handler(self):
        handler = FastFailHandler(enabled=False)
        assert handler.enabled is False

    def test_custom_logger(self):
        custom_logger = logging.getLogger("test.custom")
        handler = FastFailHandler(logger=custom_logger)
        assert handler.logger is custom_logger

    def test_default_cascade_thresholds(self, real_fast_fail_handler):
        """Handler has sensible default cascade thresholds."""
        h = real_fast_fail_handler
        assert h.cascade_thresholds[ErrorCategory.TIMEOUT] == 3
        assert h.cascade_thresholds[ErrorCategory.DOCKER_RUNTIME] == 2
        assert h.cascade_thresholds[ErrorCategory.SERVICE_START] == 3
        assert h.cascade_thresholds[ErrorCategory.NETWORK_SETUP] == 2
        assert h.cascade_thresholds[ErrorCategory.COMMAND_EXECUTION] == 5
        assert h.cascade_thresholds[ErrorCategory.TEST_EXECUTION] == 4


class TestHandleError:
    """Test handle_error() with different error types and severities."""

    def test_low_severity_continues(self, real_fast_fail_handler):
        """LOW severity errors return True (continue execution)."""
        err = PantherException(
            "minor", ErrorSeverity.LOW, ErrorCategory.COMMAND_EXECUTION
        )
        result = real_fast_fail_handler.handle_error(err)
        assert result is True
        assert real_fast_fail_handler.error_count == 1

    def test_medium_severity_continues(self, real_fast_fail_handler):
        """MEDIUM severity errors return True (continue execution)."""
        err = PantherException("warning", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        result = real_fast_fail_handler.handle_error(err)
        assert result is True

    def test_high_severity_stops_current_operation(self, real_fast_fail_handler):
        """HIGH severity errors return False (stop current operation)."""
        err = PantherException("bad", ErrorSeverity.HIGH, ErrorCategory.DOCKER_RUNTIME)
        result = real_fast_fail_handler.handle_error(err, raise_on_critical=False)
        assert result is False

    def test_critical_raises_by_default(self, real_fast_fail_handler):
        """CRITICAL errors are re-raised when raise_on_critical is True."""
        err = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        with pytest.raises(PantherException, match="fatal"):
            real_fast_fail_handler.handle_error(err)

    def test_critical_returns_false_when_not_raising(self, real_fast_fail_handler):
        """CRITICAL errors return False when raise_on_critical is False."""
        err = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        result = real_fast_fail_handler.handle_error(err, raise_on_critical=False)
        assert result is False

    def test_critical_error_stored(self, real_fast_fail_handler):
        """CRITICAL errors are stored on the handler for later retrieval."""
        err = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        real_fast_fail_handler.handle_error(err, raise_on_critical=False)
        assert _fields(real_fast_fail_handler.critical_error) == _fields(err)

    @pytest.mark.parametrize("raise_on_critical", [True, False])
    def test_a_kept_error_keeps_no_frame_it_was_raised_through(
        self, real_fast_fail_handler, raise_on_critical
    ):
        """The history and critical_error keep a copy of the error, frames dropped.

        The error was raised from a frame holding a large local, during the
        handling of another error. The copy keeps neither the frame nor the
        other error; the error the handler raises is the one it was given,
        its traceback and context whole.
        """

        def fail():
            output = "the whole output of a build\n" * 1000
            try:
                raise ValueError(output[:40])
            except ValueError:
                raise DockerBuildException("build fail", "img", "Dockerfile", "boom")

        with pytest.raises(DockerBuildException) as failed:
            fail()
        error = failed.value
        handler = real_fast_fail_handler

        if raise_on_critical:
            with pytest.raises(DockerBuildException) as raised:
                handler.handle_error(error)
            assert raised.value is error
        else:
            assert handler.handle_error(error, raise_on_critical=False) is False

        [(_, kept)] = handler.error_history
        assert handler.critical_error is kept
        assert kept is not error
        assert _fields(kept) == _fields(error)
        assert _kept_frames(kept) == []
        assert isinstance(error.__context__, ValueError)
        assert any(frame.f_code is fail.__code__ for frame in _kept_frames(error))

    def test_disabled_handler_always_continues(self):
        """When disabled, handle_error always returns True regardless of severity."""
        handler = FastFailHandler(enabled=False)
        critical = PantherException(
            "fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE
        )
        result = handler.handle_error(critical, raise_on_critical=False)
        # When disabled, returns True (continue) for everything
        assert result is True

    def test_regular_exception_wrapped(self, real_fast_fail_handler):
        """Non-PantherException errors are wrapped as MEDIUM/COMMAND_EXECUTION."""
        err = ValueError("raw python error")
        result = real_fast_fail_handler.handle_error(err)
        assert result is True  # MEDIUM severity => continue
        assert real_fast_fail_handler.error_count == 1
        # Stored in history as a PantherException wrapping the original
        _, stored = real_fast_fail_handler.error_history[0]
        assert isinstance(stored, PantherException)
        assert stored.category == ErrorCategory.COMMAND_EXECUTION
        assert stored.severity == ErrorSeverity.MEDIUM

    def test_error_history_grows(self, real_fast_fail_handler):
        """Each handle_error call appends to error_history."""
        for i in range(5):
            err = PantherException(
                f"error {i}", ErrorSeverity.LOW, ErrorCategory.COMMAND_EXECUTION
            )
            real_fast_fail_handler.handle_error(err)
        assert len(real_fast_fail_handler.error_history) == 5
        assert real_fast_fail_handler.error_count == 5

    def test_error_history_trimmed_at_100(self, real_fast_fail_handler):
        """Error history is trimmed to the last 100 entries."""
        for i in range(110):
            err = PantherException(
                f"e{i}", ErrorSeverity.LOW, ErrorCategory.COMMAND_EXECUTION
            )
            real_fast_fail_handler.handle_error(err)
        assert len(real_fast_fail_handler.error_history) <= 100
        assert real_fast_fail_handler.error_count == 110

    def test_handle_docker_build_exception(self, real_fast_fail_handler):
        """DockerBuildException (CRITICAL) is raised by handle_error."""
        err = DockerBuildException("build fail", "img", "Dockerfile")
        with pytest.raises(DockerBuildException):
            real_fast_fail_handler.handle_error(err)

    def test_handle_service_start_exception(self, real_fast_fail_handler):
        """ServiceStartException (HIGH) stops current operation without raising."""
        err = ServiceStartException("start fail", "picoquic")
        result = real_fast_fail_handler.handle_error(err, raise_on_critical=False)
        assert result is False


class TestCascadeDetection:
    """Test detect_cascade() and cascade-related behavior."""

    def test_no_cascade_below_threshold(self, real_fast_fail_handler):
        """No cascade when error count is below threshold."""
        err = PantherException("timeout", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        # Threshold for TIMEOUT is 3; add 2 errors (below threshold)
        real_fast_fail_handler.error_history.append((datetime.now(), err))
        real_fast_fail_handler.error_history.append((datetime.now(), err))
        result = real_fast_fail_handler.detect_cascade(err)
        assert result is None

    def test_cascade_at_threshold(self, real_fast_fail_handler):
        """Cascade detected when error count reaches threshold."""
        err = PantherException("timeout", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        # TIMEOUT threshold is 3; add 3 errors to history (including current)
        for _ in range(3):
            real_fast_fail_handler.error_history.append((datetime.now(), err))
        result = real_fast_fail_handler.detect_cascade(err)
        assert result is not None
        assert isinstance(result, ErrorCascadeException)
        assert result.category == ErrorCategory.CASCADE

    def test_cascade_only_same_category(self, real_fast_fail_handler):
        """Cascade detection only counts errors of the same category."""
        timeout_err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        docker_err = PantherException(
            "d", ErrorSeverity.MEDIUM, ErrorCategory.DOCKER_RUNTIME
        )
        # Mix categories: 2 timeout + 2 docker (both below their thresholds)
        now = datetime.now()
        real_fast_fail_handler.error_history.extend(
            [
                (now, timeout_err),
                (now, docker_err),
                (now, timeout_err),
                (now, docker_err),
            ]
        )
        # TIMEOUT threshold=3, only 2 timeout errors => no cascade
        assert real_fast_fail_handler.detect_cascade(timeout_err) is None
        # DOCKER_RUNTIME threshold=2, exactly 2 docker errors => cascade
        assert real_fast_fail_handler.detect_cascade(docker_err) is not None

    def test_cascade_respects_time_window(self, real_fast_fail_handler):
        """Old errors outside the time window are not counted."""
        err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        old_time = datetime.now() - timedelta(
            seconds=real_fast_fail_handler.cascade_time_window + 60
        )
        # Add 3 old errors (outside window)
        for _ in range(3):
            real_fast_fail_handler.error_history.append((old_time, err))
        # 3 old TIMEOUT errors, but they are outside time window
        result = real_fast_fail_handler.detect_cascade(err)
        assert result is None

    def test_cascade_upgrades_severity_in_handle_error(self, real_fast_fail_handler):
        """When a cascade is detected, handle_error upgrades the error severity."""
        err = PantherException("timeout", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        # Add enough errors to trigger cascade (threshold for TIMEOUT = 3)
        for _ in range(3):
            real_fast_fail_handler.handle_error(err)
        # The 4th error should trigger cascade detection during handle_error
        # The cascade creates an ErrorCascadeException (HIGH severity)
        # So handle_error should return False (HIGH => stop)
        result = real_fast_fail_handler.handle_error(err, raise_on_critical=False)
        assert result is False

    def test_set_cascade_threshold(self, real_fast_fail_handler):
        """Custom cascade thresholds are respected."""
        real_fast_fail_handler.set_cascade_threshold(ErrorCategory.TIMEOUT, 1)
        err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        real_fast_fail_handler.error_history.append((datetime.now(), err))
        result = real_fast_fail_handler.detect_cascade(err)
        assert result is not None

    def test_default_threshold_for_unconfigured_category(self, real_fast_fail_handler):
        """Categories without explicit thresholds use default of 5."""
        err = PantherException("cfg", ErrorSeverity.MEDIUM, ErrorCategory.CONFIGURATION)
        # CONFIGURATION is not in default cascade_thresholds => default is 5
        for _ in range(4):
            real_fast_fail_handler.error_history.append((datetime.now(), err))
        assert real_fast_fail_handler.detect_cascade(err) is None
        real_fast_fail_handler.error_history.append((datetime.now(), err))
        assert real_fast_fail_handler.detect_cascade(err) is not None


class TestGetCascadeRisk:
    """Test get_cascade_risk() risk scoring."""

    def test_zero_risk_no_errors(self, real_fast_fail_handler):
        """Risk is 0.0 when there are no errors for a category."""
        risk = real_fast_fail_handler.get_cascade_risk(ErrorCategory.TIMEOUT)
        assert risk == 0.0

    def test_partial_risk(self, real_fast_fail_handler):
        """Risk is proportional to error count vs threshold."""
        err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        # TIMEOUT threshold=3, add 1 error => risk = 1/3
        real_fast_fail_handler.error_history.append((datetime.now(), err))
        risk = real_fast_fail_handler.get_cascade_risk(ErrorCategory.TIMEOUT)
        assert abs(risk - 1.0 / 3.0) < 0.01

    def test_full_risk_capped_at_one(self, real_fast_fail_handler):
        """Risk is capped at 1.0 even if errors exceed threshold."""
        err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        for _ in range(10):
            real_fast_fail_handler.error_history.append((datetime.now(), err))
        risk = real_fast_fail_handler.get_cascade_risk(ErrorCategory.TIMEOUT)
        assert risk == 1.0


class TestGetErrorPatterns:
    """Test get_error_patterns() analysis."""

    def test_empty_history_returns_empty(self, real_fast_fail_handler):
        """No patterns when history is empty."""
        patterns = real_fast_fail_handler.get_error_patterns()
        assert patterns == {}

    def test_single_category_single_window(self, real_fast_fail_handler):
        """Errors within 60s grouped into a single window."""
        err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        now = datetime.now()
        for _ in range(3):
            real_fast_fail_handler.error_history.append((now, err))
        patterns = real_fast_fail_handler.get_error_patterns()
        assert ErrorCategory.TIMEOUT in patterns
        windows = patterns[ErrorCategory.TIMEOUT]
        assert len(windows) == 1
        assert windows[0][1] == 3  # count

    def test_multiple_categories(self, real_fast_fail_handler):
        """Patterns are grouped per category."""
        now = datetime.now()
        t_err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        d_err = PantherException(
            "d", ErrorSeverity.MEDIUM, ErrorCategory.DOCKER_RUNTIME
        )
        real_fast_fail_handler.error_history.extend(
            [
                (now, t_err),
                (now, t_err),
                (now, d_err),
            ]
        )
        patterns = real_fast_fail_handler.get_error_patterns()
        assert ErrorCategory.TIMEOUT in patterns
        assert ErrorCategory.DOCKER_RUNTIME in patterns
        assert patterns[ErrorCategory.TIMEOUT][0][1] == 2
        assert patterns[ErrorCategory.DOCKER_RUNTIME][0][1] == 1


class TestGetErrorSummary:
    """Test get_error_summary() output structure."""

    def test_empty_summary(self, real_fast_fail_handler):
        """Summary on fresh handler has zeros and empty lists."""
        summary = real_fast_fail_handler.get_error_summary()
        assert summary["total_errors"] == 0
        assert summary["critical_error"] is None
        assert summary["errors_by_category"] == {}
        assert summary["errors_by_severity"] == {}
        assert summary["recent_errors"] == []
        assert summary["cascades_detected"] == []

    def test_summary_after_errors(self, real_fast_fail_handler):
        """Summary reflects errors that were handled."""
        err_low = PantherException(
            "lo", ErrorSeverity.LOW, ErrorCategory.COMMAND_EXECUTION
        )
        err_med = PantherException("med", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        real_fast_fail_handler.handle_error(err_low)
        real_fast_fail_handler.handle_error(err_med)

        summary = real_fast_fail_handler.get_error_summary()
        assert summary["total_errors"] == 2
        assert summary["errors_by_category"]["command_execution"] == 1
        assert summary["errors_by_category"]["timeout"] == 1
        assert summary["errors_by_severity"]["LOW"] == 1
        assert summary["errors_by_severity"]["MEDIUM"] == 1
        assert len(summary["recent_errors"]) == 2

    def test_summary_critical_error_field(self, real_fast_fail_handler):
        """Summary includes critical error string when present."""
        err = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        real_fast_fail_handler.handle_error(err, raise_on_critical=False)
        summary = real_fast_fail_handler.get_error_summary()
        assert summary["critical_error"] == "fatal"

    def test_summary_recent_errors_capped_at_10(self, real_fast_fail_handler):
        """Recent errors list shows at most 10 entries."""
        for i in range(15):
            err = PantherException(
                f"e{i}", ErrorSeverity.LOW, ErrorCategory.COMMAND_EXECUTION
            )
            real_fast_fail_handler.handle_error(err)
        summary = real_fast_fail_handler.get_error_summary()
        assert len(summary["recent_errors"]) == 10

    def test_summary_cascade_detection(self, real_fast_fail_handler):
        """Summary detects cascades in the error history."""
        err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        # TIMEOUT threshold=3, add 3+ errors => cascade detected in summary
        for _ in range(4):
            real_fast_fail_handler.handle_error(err)
        summary = real_fast_fail_handler.get_error_summary()
        assert len(summary["cascades_detected"]) >= 1
        cascade = summary["cascades_detected"][0]
        assert cascade["category"] == "timeout"


def _cascade_readings(handler, category):
    """Return what each of the handler's three cascade readings says now.

    Args:
        handler: The handler to read.
        category: The error category to read it for.

    Returns:
        The error count of the cascade ``detect_cascade`` finds, or None; the
        count of the one ``get_error_summary`` lists, or None; and the risk.
    """
    error = PantherException("probe", ErrorSeverity.MEDIUM, category)
    cascade = handler.detect_cascade(error)
    listed = [
        entry["count"]
        for entry in handler.get_error_summary()["cascades_detected"]
        if entry["category"] == category.value
    ]
    return (
        cascade.context["error_count"] if cascade else None,
        listed[0] if listed else None,
        handler.get_cascade_risk(category),
    )


class TestOneCascadeWindow:
    """The detection, the summary and the risk count over one window.

    The window is the last errors of any category inside the time window:
    twice as many as the largest threshold, rounded up, and at least 10.
    """

    @staticmethod
    def _add(handler, category, count, age=0):
        """Add ``count`` errors of a category, ``age`` seconds old, to the history."""
        error = PantherException("e", ErrorSeverity.MEDIUM, category)
        when = datetime.now() - timedelta(seconds=age)
        handler.error_history.extend([(when, error)] * count)

    def test_a_threshold_above_ten_is_reached_in_all_three(
        self, real_fast_fail_handler
    ):
        """30 errors reach a threshold of 11, and each reading says so."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds[ErrorCategory.TIMEOUT] = 11
        self._add(handler, ErrorCategory.TIMEOUT, 30)

        assert _cascade_readings(handler, ErrorCategory.TIMEOUT) == (22, 22, 1.0)

    def test_one_other_error_hides_no_cascade_of_a_threshold_above_ten(
        self, real_fast_fail_handler
    ):
        """24 timeouts with another error among them reach a threshold of 11."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds[ErrorCategory.TIMEOUT] = 11
        self._add(handler, ErrorCategory.TIMEOUT, 15)
        self._add(handler, ErrorCategory.RESOURCE, 1)
        self._add(handler, ErrorCategory.TIMEOUT, 9)

        # 21 of the last 22 errors are timeouts
        assert _cascade_readings(handler, ErrorCategory.TIMEOUT) == (21, 21, 1.0)

    @pytest.mark.parametrize(
        ("threshold", "readings"),
        [
            (12.0, (24, 24, 1.0)),
            (12.3, (25, 25, 1.0)),
            (float("inf"), (None, None, 0.0)),
        ],
    )
    def test_a_threshold_that_is_no_int_is_read_without_an_error(
        self, real_fast_fail_handler, threshold, readings
    ):
        """A float sets the window too, and an infinite one is never reached."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds[ErrorCategory.TIMEOUT] = threshold
        self._add(handler, ErrorCategory.TIMEOUT, 30)

        assert _cascade_readings(handler, ErrorCategory.TIMEOUT) == readings

    @pytest.mark.parametrize(
        "threshold", [float("nan"), float("-inf")], ids=["nan", "minus-infinity"]
    )
    def test_a_threshold_that_is_no_number_breaks_no_other_category(
        self, real_fast_fail_handler, threshold
    ):
        """Five errors of another category are read, and stop, as ever."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds = {ErrorCategory.TIMEOUT: threshold}
        # 13 errors, so that the window's bound is read too
        self._add(handler, ErrorCategory.CONFIGURATION, 8)
        self._add(handler, ErrorCategory.RESOURCE, 4)
        error = PantherException("r", ErrorSeverity.MEDIUM, ErrorCategory.RESOURCE)

        assert handler.handle_error(error) is False
        assert _cascade_readings(handler, ErrorCategory.RESOURCE) == (5, 5, 1.0)

    def test_a_nan_threshold_does_not_narrow_the_window_of_another(
        self, real_fast_fail_handler
    ):
        """The threshold of 11 sets the window, though NaN comes first."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds = {
            ErrorCategory.TIMEOUT: float("nan"),
            ErrorCategory.RESOURCE: 11,
        }
        self._add(handler, ErrorCategory.RESOURCE, 30)

        assert _cascade_readings(handler, ErrorCategory.RESOURCE) == (22, 22, 1.0)

    def test_without_any_threshold_the_default_of_five_holds(
        self, real_fast_fail_handler
    ):
        """An empty table leaves the last ten errors and a threshold of five."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds = {}
        self._add(handler, ErrorCategory.CONFIGURATION, 8)
        self._add(handler, ErrorCategory.TIMEOUT, 5)

        assert _cascade_readings(handler, ErrorCategory.TIMEOUT) == (5, 5, 1.0)

    def test_the_error_that_reaches_a_threshold_above_ten_stops(
        self, real_fast_fail_handler
    ):
        """The handler lets ten errors through and stops on the eleventh."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds[ErrorCategory.TIMEOUT] = 11
        error = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)

        assert [handler.handle_error(error) for _ in range(11)] == [True] * 10 + [False]

    def test_the_largest_threshold_sets_the_window_of_every_category(
        self, real_fast_fail_handler
    ):
        """30 errors of one category count when another's threshold is 15."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds[ErrorCategory.TIMEOUT] = 15
        self._add(handler, ErrorCategory.DOCKER_RUNTIME, 35)

        assert _cascade_readings(handler, ErrorCategory.DOCKER_RUNTIME) == (30, 30, 1.0)

    def test_with_low_thresholds_the_last_ten_errors_still_count(
        self, real_fast_fail_handler
    ):
        """Thresholds of 2 do not narrow the window below ten errors."""
        handler = real_fast_fail_handler
        handler.cascade_thresholds = dict.fromkeys(handler.cascade_thresholds, 2)
        self._add(handler, ErrorCategory.TIMEOUT, 2)
        self._add(handler, ErrorCategory.CONFIGURATION, 8)

        assert _cascade_readings(handler, ErrorCategory.TIMEOUT) == (2, 2, 1.0)

    def test_errors_older_than_the_time_window_count_in_none(
        self, real_fast_fail_handler
    ):
        """The summary lists no cascade of errors that are too old."""
        handler = real_fast_fail_handler
        self._add(
            handler, ErrorCategory.TIMEOUT, 4, age=handler.cascade_time_window + 60
        )

        assert _cascade_readings(handler, ErrorCategory.TIMEOUT) == (None, None, 0.0)
        assert handler.get_error_summary()["errors_by_category"] == {"timeout": 4}

    @pytest.mark.parametrize(
        ("later", "readings"), [(7, (3, 3, 1.0)), (8, (None, None, 2 / 3))]
    )
    def test_with_the_default_thresholds_the_last_ten_errors_count(
        self, real_fast_fail_handler, later, readings
    ):
        """Three timeouts are a cascade until later errors push one out."""
        handler = real_fast_fail_handler
        self._add(handler, ErrorCategory.TIMEOUT, 3)
        self._add(handler, ErrorCategory.CONFIGURATION, later)

        assert _cascade_readings(handler, ErrorCategory.TIMEOUT) == readings


class TestCheckCritical:
    """Test check_critical() behavior."""

    def test_no_critical_does_nothing(self, real_fast_fail_handler):
        """check_critical does not raise when no critical error exists."""
        real_fast_fail_handler.check_critical()  # should not raise

    def test_raises_stored_critical(self, real_fast_fail_handler):
        """check_critical raises the stored critical error."""
        err = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        real_fast_fail_handler.handle_error(err, raise_on_critical=False)
        with pytest.raises(PantherException, match="fatal"):
            real_fast_fail_handler.check_critical()

    def test_disabled_handler_check_critical_does_not_raise(self):
        """check_critical does not raise when handler is disabled."""
        handler = FastFailHandler(enabled=False)
        err = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        handler.handle_error(err, raise_on_critical=False)
        # critical_error is set, but handler is disabled => no raise
        handler.check_critical()  # should not raise


class TestClearHistory:
    """Test clear_history() reset behavior."""

    def test_clear_resets_all_counters(self, real_fast_fail_handler):
        """clear_history resets error count, history, and critical error."""
        err = PantherException("e", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        crit = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        real_fast_fail_handler.handle_error(err)
        real_fast_fail_handler.handle_error(crit, raise_on_critical=False)

        assert real_fast_fail_handler.error_count == 2
        assert real_fast_fail_handler.critical_error is not None
        assert len(real_fast_fail_handler.error_history) == 2

        real_fast_fail_handler.clear_history()

        assert real_fast_fail_handler.error_count == 0
        assert real_fast_fail_handler.critical_error is None
        assert real_fast_fail_handler.error_history == []

    def test_clear_allows_check_critical_to_pass(self, real_fast_fail_handler):
        """After clearing, check_critical does not raise."""
        crit = PantherException("fatal", ErrorSeverity.CRITICAL, ErrorCategory.RESOURCE)
        real_fast_fail_handler.handle_error(crit, raise_on_critical=False)
        real_fast_fail_handler.clear_history()
        real_fast_fail_handler.check_critical()  # should not raise


class TestFormatError:
    """Test _format_error() output format."""

    def test_format_includes_category_severity_message(self, real_fast_fail_handler):
        """Formatted string includes category, severity, and message."""
        err = PantherException(
            "disk full",
            ErrorSeverity.CRITICAL,
            ErrorCategory.RESOURCE,
            context={"disk": "/dev/sda1"},
        )
        formatted = real_fast_fail_handler._format_error(err)
        assert "RESOURCE" in formatted
        assert "CRITICAL" in formatted
        assert "disk full" in formatted
        assert "disk=/dev/sda1" in formatted

    def test_format_empty_context(self, real_fast_fail_handler):
        """Formatting works with empty context."""
        err = PantherException("err", ErrorSeverity.LOW, ErrorCategory.TIMEOUT)
        formatted = real_fast_fail_handler._format_error(err)
        assert "TIMEOUT" in formatted
        assert "err" in formatted


# ---------------------------------------------------------------------------
# Integration-style scenarios
# ---------------------------------------------------------------------------


class TestFastFailIntegration:
    """End-to-end scenarios combining multiple FastFailHandler features."""

    def test_mixed_errors_with_cascade_and_summary(self, real_fast_fail_handler):
        """Simulate a realistic error sequence and verify summary."""
        h = real_fast_fail_handler
        # Several timeouts
        for _ in range(4):
            err = PantherException(
                "timeout", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT
            )
            h.handle_error(err)
        docker_err = PantherException(
            "docker", ErrorSeverity.HIGH, ErrorCategory.DOCKER_RUNTIME
        )
        h.handle_error(docker_err, raise_on_critical=False)

        summary = h.get_error_summary()
        assert summary["total_errors"] == 5
        assert summary["errors_by_category"]["timeout"] == 4
        assert summary["errors_by_category"]["docker_runtime"] == 1

    def test_cascade_then_clear_then_new_errors(self, real_fast_fail_handler):
        """Cascade triggers, history cleared, new errors start fresh."""
        h = real_fast_fail_handler
        err = PantherException("t", ErrorSeverity.MEDIUM, ErrorCategory.TIMEOUT)
        for _ in range(4):
            h.handle_error(err)
        # Cascade should be detectable
        assert h.detect_cascade(err) is not None

        h.clear_history()

        # After clear, no cascade
        assert h.detect_cascade(err) is None
        assert h.error_count == 0

    def test_docker_build_failure_triggers_immediate_stop(self, real_fast_fail_handler):
        """A DockerBuildException immediately raises."""
        err = DockerBuildException("build fail", "myimg", "Dockerfile")
        with pytest.raises(DockerBuildException, match="build fail"):
            real_fast_fail_handler.handle_error(err)
        assert _fields(real_fast_fail_handler.critical_error) == _fields(err)

    def test_error_severity_ordering(self):
        """Verify ErrorSeverity enum values are ordered correctly."""
        assert ErrorSeverity.LOW.value < ErrorSeverity.MEDIUM.value
        assert ErrorSeverity.MEDIUM.value < ErrorSeverity.HIGH.value
        assert ErrorSeverity.HIGH.value < ErrorSeverity.CRITICAL.value


# ---------------------------------------------------------------------------
# A failed Buildx build's error, as the Docker builder's handler keeps it
# ---------------------------------------------------------------------------

# The Docker command line is replaced at the subprocess boundary only
SUBPROCESS_RUN = "panther.core.docker_builder.docker_builder.subprocess.run"
SUBPROCESS_POPEN = "panther.core.docker_builder.docker_builder.subprocess.Popen"
OS_KILLPG = "panther.core.docker_builder.docker_builder.os.killpg"
DOCKER_MODULE = "panther.core.docker_builder.docker_builder.docker"
# No process holds this id, on Linux or macOS
NO_SUCH_PROCESS = 2**30
# How long a fake build waits for the builder, at most, so a wrong build
# cannot hang the suite
FAKE_WAIT_SECONDS = 5
BUILD_LINES = tuple(f"#5 output line {number:03d}\n" for number in range(50))
# A BuildKit Dockerfile, which only Buildx builds
BUILDKIT_DOCKERFILE = (
    "FROM ubuntu:22.04\nRUN --mount=type=cache,target=/var/cache/apt true\n"
)


def _docker_cli(cmd, *args, **kwargs):
    """Answer a ``docker`` command but the build: Buildx 0.17.0, context default."""
    cmd = list(cmd)
    if cmd[:3] == ["docker", "buildx", "version"]:
        return subprocess.CompletedProcess(
            cmd, 0, "github.com/docker/buildx v0.17.0 6ae7e64\n", ""
        )
    if cmd[:3] == ["docker", "context", "show"]:
        return subprocess.CompletedProcess(cmd, 0, "default\n", "")
    return subprocess.CompletedProcess(cmd, 0, "", "")


class _Pipe:
    """One text pipe of a fake build: its lines, then its end.

    A pipe of a build that hangs stays open after its lines until the build
    is killed.
    """

    def __init__(self, lines, killed, hangs):
        """Store the lines; none is given yet."""
        self.lines = list(lines)
        self.killed = killed
        self.hangs = hangs
        # Set when every line was given and the next one was asked for
        self.drained = threading.Event()

    def readline(self):
        """Give the next line, or "" at the end."""
        if self.lines:
            return self.lines.pop(0)
        self.drained.set()
        if self.hangs:
            self.killed.wait(FAKE_WAIT_SECONDS)
        return ""

    def close(self):
        """Close the pipe."""


class _BuildProcess:
    """A ``docker buildx build`` that prints its lines, then exits 1 or hangs.

    A build that hangs goes silent after its lines: a wait with a timeout
    raises ``TimeoutExpired`` once both pipes gave their lines, and only the
    kill ends it and its pipes.
    """

    def __init__(self, hangs):
        """Start the process: its pipes, not yet read."""
        self.hangs = hangs
        self.killed = threading.Event()
        self.returncode = None
        self.pid = NO_SUCH_PROCESS
        self.stdout = _Pipe(BUILD_LINES, self.killed, hangs)
        self.stderr = _Pipe(["ERROR: failed to solve\n"], self.killed, hangs)

    def poll(self):
        """Return the exit code, or None while it runs."""
        if self.killed.is_set():
            self.returncode = -9
        elif not self.hangs:
            self.returncode = 1
        return self.returncode

    def wait(self, timeout=None):
        """Wait for the process to end, as ``Popen.wait`` does."""
        if self.hangs and not self.killed.is_set():
            if timeout is not None:
                self.stdout.drained.wait(FAKE_WAIT_SECONDS)
                self.stderr.drained.wait(FAKE_WAIT_SECONDS)
                raise subprocess.TimeoutExpired("docker buildx build", timeout)
            self.killed.wait(FAKE_WAIT_SECONDS)
        return self.poll()

    def kill(self):
        """Kill the process: a silent pipe ends."""
        self.killed.set()


def _failed_build(client, tmp_path, process):
    """Run one Buildx build that fails, ``process`` as its ``docker buildx build``.

    The builder is made with the fake command line in place: a builder looks
    for Buildx when it is made.

    Args:
        client: The mocked Docker client.
        tmp_path: The build context's folder.
        process: The ``docker buildx build`` process.

    Returns:
        The builder, and the DockerBuildException the build raised.
    """
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(BUILDKIT_DOCKERFILE)
    with (
        patch(SUBPROCESS_RUN, side_effect=_docker_cli),
        patch(SUBPROCESS_POPEN, return_value=process),
        patch(OS_KILLPG, side_effect=lambda *_: process.kill()),
    ):
        DockerBuilder.reset_singleton()
        with patch(DOCKER_MODULE) as docker_module:
            docker_module.from_env.return_value = client
            docker_module.errors = docker.errors
            builder = DockerBuilder(build_log_file=False)
        with pytest.raises(DockerBuildException) as raised:
            builder.build_image(
                impl_name="picoquic",
                version="rfc9000",
                dockerfile_path=dockerfile,
                context_path=tmp_path,
                config={
                    "build_mode": "",
                    "runtime_mode": "minimal",
                    "z3_source": "local",
                    "commit": "abc123",
                    "dependencies": {},
                },
            )
    return builder, raised.value


class TestAFailedBuildsError:
    """What a failed Buildx build's error keeps of the build."""

    def test_the_kept_error_of_a_failed_build_keeps_no_frame_of_the_build(
        self, mock_docker_client, tmp_path, monkeypatch
    ):
        """The builder's handler keeps the build's error without the build's frame.

        The error the build raises still has the build's frame, whose result
        holds the build's whole output.
        """
        monkeypatch.chdir(tmp_path)

        builder, error = _failed_build(
            mock_docker_client, tmp_path, _BuildProcess(hangs=False)
        )

        assert "Buildx build failed" in str(error)
        handler = builder.fast_fail_handler
        assert _fields(handler.critical_error) == _fields(error)
        assert handler.error_history
        for _, kept in handler.error_history:
            assert _kept_frames(kept) == []
        assert any(
            isinstance(value, subprocess.CompletedProcess)
            and BUILD_LINES[-1] in (value.stdout or "")
            for frame in _kept_frames(error)
            for value in frame.f_locals.values()
        )

    def test_a_timed_out_builds_error_chains_a_timeout_without_the_output(
        self, mock_docker_client, tmp_path, monkeypatch
    ):
        """The timeout a timed-out build's error is raised during keeps no output."""
        monkeypatch.chdir(tmp_path)

        _, error = _failed_build(
            mock_docker_client, tmp_path, _BuildProcess(hangs=True)
        )

        assert "Buildx build timeout after 2 hours" in str(error)
        timeout = error.__context__
        assert isinstance(timeout, subprocess.TimeoutExpired)
        assert timeout.cmd[:3] == ["docker", "buildx", "build"]
        assert timeout.output is None
        assert timeout.stderr is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

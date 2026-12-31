"""Cleanup logs one summary line of the command audit, when the audit wrote its file.

Right after the experiment status line, the real ``cleanup`` of a real
``ExperimentManager`` logs one INFO line from the audit observer's
``get_audit_summary()``: how many services, command records and modifications
the audit holds, and its file. An audit that recorded no command, modification
or configuration event wrote no file, and cleanup logs no line for it.
"""

import logging

import pytest

from panther.core.events.service.events import (
    CommandGeneratedEvent,
    CommandModifiedEvent,
)
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver


class _Recorder(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.rows = []

    def emit(self, record):
        self.rows.append((record.levelname, record.getMessage()))


@pytest.fixture
def recorded(real_experiment_manager):
    """Attach a recording handler to the manager's own logger."""
    recorder = _Recorder()
    real_experiment_manager.logger.addHandler(recorder)
    yield recorder
    real_experiment_manager.logger.removeHandler(recorder)


def audit_lines(recorder):
    """Return the INFO messages that start with "Command audit"."""
    return [
        message
        for level, message in recorder.rows
        if level == "INFO" and message.startswith("Command audit")
    ]


class TestWithTheAuditOn:
    """The experiment's config switches the command audit on."""

    @pytest.fixture
    def minimal_global_config(self, minimal_global_config):
        """Return the minimal config with the command audit switched on."""
        config = minimal_global_config.model_copy(deep=True)
        config.observers.command_audit.enabled = True
        return config

    def test_cleanup_logs_the_audits_summary_after_the_status_line(
        self, real_experiment_manager, recorded
    ):
        manager = real_experiment_manager
        observer = manager.event_manager.get_observer_by_type(CommandAuditObserver)
        assert observer is not None
        # Two services, one of them with two phases: three records
        for service, phase in (
            ("server", "pre_compile"),
            ("server", "run"),
            ("client", "run"),
        ):
            manager.event_manager.notify(
                CommandGeneratedEvent(
                    service_id=f"{service}:{phase}:final",
                    service_name=service,
                    phase=phase,
                    command=f"./{service}",
                    command_type="final",
                )
            )
        manager.event_manager.notify(
            CommandModifiedEvent(
                service_id="strace_server_strace_wrapper",
                service_name="server",
                phase="run",
                original_command="pre_run_cmds=[]",
                modified_command="pre_run_cmds=['echo strace-pre']",
                modifier="strace",
            )
        )

        manager.cleanup()

        assert audit_lines(recorded) == [
            "Command audit: 2 services, 3 commands, 1 modifications in "
            f"{observer.audit_file}"
        ]
        messages = [message for level, message in recorded.rows if level == "INFO"]
        status = next(
            i
            for i, message in enumerate(messages)
            if message.startswith("Experiment status")
        )
        assert messages[status + 1] == audit_lines(recorded)[0]

    def test_cleanup_logs_no_audit_line_when_no_audited_event_arrived(
        self, real_experiment_manager, recorded
    ):
        manager = real_experiment_manager
        observer = manager.event_manager.get_observer_by_type(CommandAuditObserver)
        assert observer is not None

        manager.cleanup()

        assert audit_lines(recorded) == []
        assert not observer.audit_file.exists()
        assert [
            message
            for level, message in recorded.rows
            if level == "INFO" and message.startswith("Experiment status")
        ] != []


def test_cleanup_logs_no_audit_line_when_the_audit_is_off(
    real_experiment_manager, recorded
):
    assert (
        real_experiment_manager.event_manager.get_observer_by_type(CommandAuditObserver)
        is None
    )

    real_experiment_manager.cleanup()

    assert audit_lines(recorded) == []

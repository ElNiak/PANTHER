#!/usr/bin/env python3.10
"""Tests for CommandAuditObserver using real implementations.

Tests the real CommandAuditObserver from
panther/core/observer/impl/command_audit_observer.py which tracks command
generation and modification events, maintains an audit trail, and writes
audit JSON to disk.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

pytestmark = [pytest.mark.command_audit]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_cmd_gen_started_event(
    service_id: str = "svc-1",
    service_name: str = "picoquic",
    phase: str = "run",
    config: Dict[str, Any] | None = None,
):
    """Create a real CommandGenerationStartedEvent."""
    from panther.core.events.service.events import CommandGenerationStartedEvent

    return CommandGenerationStartedEvent(
        service_id=service_id,
        service_name=service_name,
        phase=phase,
        config=config,
    )


def _make_cmd_generated_event(
    service_id: str = "svc-1",
    service_name: str = "picoquic",
    phase: str = "run",
    command: str = "echo hello",
    command_type: str | None = None,
    test_name: str | None = None,
):
    """Create a real CommandGeneratedEvent."""
    from panther.core.events.service.events import CommandGeneratedEvent

    return CommandGeneratedEvent(
        service_id=service_id,
        service_name=service_name,
        phase=phase,
        command=command,
        command_type=command_type,
        test_name=test_name,
    )


def _make_cmd_modified_event(
    service_id: str = "svc-1",
    service_name: str = "picoquic",
    phase: str = "run",
    original_command: str = "echo hello",
    modified_command: str = "strace echo hello",
    modifier: str = "strace",
    modification_details: Dict[str, Any] | None = None,
    test_name: str | None = None,
):
    """Create a real CommandModifiedEvent."""
    from panther.core.events.service.events import CommandModifiedEvent

    return CommandModifiedEvent(
        service_id=service_id,
        service_name=service_name,
        phase=phase,
        original_command=original_command,
        modified_command=modified_command,
        modifier=modifier,
        modification_details=modification_details,
        test_name=test_name,
    )


def _make_config_generated_event(
    service_id: str = "experiment-1",
    config_type: str = "docker-compose",
    config_path: str = "/tmp/docker-compose.yml",
    config_content: str | None = None,
    services_included: list[str] | None = None,
):
    """Create a real ConfigGeneratedEvent."""
    from panther.core.events.service.events import ConfigGeneratedEvent

    return ConfigGeneratedEvent(
        service_id=service_id,
        config_type=config_type,
        config_path=config_path,
        config_content=config_content,
        services_included=services_included,
    )


def _make_observer(tmp_path: Path):
    """Create a real CommandAuditObserver pointing at tmp_path."""
    from panther.core.observer.impl.command_audit_observer import CommandAuditObserver

    audit_dir = tmp_path / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    return CommandAuditObserver(output_dir=audit_dir)


# ===================================================================
# Construction and Initialization
# ===================================================================


class TestCommandAuditObserverInit:
    """Test observer construction and initialization."""

    def test_creates_output_directory(self, tmp_path):
        """Observer creates the output directory if it does not exist."""
        from panther.core.observer.impl.command_audit_observer import (
            CommandAuditObserver,
        )

        audit_dir = tmp_path / "new_audit_dir"
        assert not audit_dir.exists()
        observer = CommandAuditObserver(output_dir=audit_dir)
        assert audit_dir.exists()
        assert observer.output_dir == audit_dir

    def test_default_observer_id(self, tmp_path):
        """Observer initializes successfully and creates output directory."""
        observer = _make_observer(tmp_path)
        assert observer.output_dir.exists()

    def test_empty_initial_state(self, tmp_path):
        """Observer starts with empty command_history and generation_in_progress."""
        observer = _make_observer(tmp_path)
        assert observer.command_history == {}
        assert observer.generation_in_progress == {}

    def test_audit_file_path(self, tmp_path):
        """Observer sets audit_file to output_dir / command_audit.json."""
        observer = _make_observer(tmp_path)
        expected = observer.output_dir / "command_audit.json"
        assert observer.audit_file == expected

    def test_uses_real_command_audit_observer_fixture(
        self, real_command_audit_observer
    ):
        """The conftest fixture produces a working observer."""
        obs = real_command_audit_observer
        assert obs.command_history == {}
        assert obs.output_dir.exists()


# ===================================================================
# on_command_generation_started
# ===================================================================


class TestHandleCommandGenerationStarted:
    """Test handling of CommandGenerationStartedEvent."""

    def test_records_generation_in_progress(self, real_command_audit_observer):
        """Event is recorded in generation_in_progress dict."""
        event = _make_cmd_gen_started_event(service_name="picoquic", phase="run")
        real_command_audit_observer.on_command_generation_started(event)

        key = "picoquic_run"
        assert key in real_command_audit_observer.generation_in_progress
        entry = real_command_audit_observer.generation_in_progress[key]
        assert entry["service_name"] == "picoquic"
        assert entry["phase"] == "run"
        assert "started_at" in entry

    def test_stores_config_from_event(self, real_command_audit_observer):
        """Config data from the event is stored in generation_in_progress."""
        cfg = {"port": 4433, "version": "rfc9000"}
        event = _make_cmd_gen_started_event(config=cfg)
        real_command_audit_observer.on_command_generation_started(event)

        key = "picoquic_run"
        assert real_command_audit_observer.generation_in_progress[key]["config"] == cfg

    def test_overwrites_previous_in_progress(self, real_command_audit_observer):
        """A second started event for the same service+phase overwrites the first."""
        e1 = _make_cmd_gen_started_event(config={"v": 1})
        e2 = _make_cmd_gen_started_event(config={"v": 2})
        real_command_audit_observer.on_command_generation_started(e1)
        real_command_audit_observer.on_command_generation_started(e2)

        key = "picoquic_run"
        assert real_command_audit_observer.generation_in_progress[key]["config"] == {
            "v": 2
        }

    def test_does_not_affect_command_history(self, real_command_audit_observer):
        """Started events do not create entries in command_history."""
        event = _make_cmd_gen_started_event()
        real_command_audit_observer.on_command_generation_started(event)
        assert real_command_audit_observer.command_history == {}


# ===================================================================
# on_command_generated
# ===================================================================


class TestHandleCommandGenerated:
    """Test handling of CommandGeneratedEvent."""

    def test_adds_to_command_history(self, real_command_audit_observer):
        """Generated event creates an entry in command_history."""
        event = _make_cmd_generated_event(
            service_name="picoquic", phase="run", command="./run.sh"
        )
        real_command_audit_observer.on_command_generated(event)

        key = "picoquic_run"
        assert key in real_command_audit_observer.command_history
        assert len(real_command_audit_observer.command_history[key]) == 1

    def test_record_contains_expected_fields(self, real_command_audit_observer):
        """The record holds service_name, phase, command, kind, test and timestamp."""
        event = _make_cmd_generated_event(
            service_name="aioquic",
            phase="setup",
            command="pip install .",
            command_type="final",
            test_name="t1",
        )
        real_command_audit_observer.on_command_generated(event)

        record = real_command_audit_observer.command_history["aioquic_setup"][0]
        assert record["service_name"] == "aioquic"
        assert record["phase"] == "setup"
        assert record["command"] == "pip install ."
        assert record["command_type"] == "final"
        assert record["test_name"] == "t1"
        assert "timestamp" in record
        assert "modifications" not in record

    def test_clears_generation_in_progress(self, real_command_audit_observer):
        """After a generated event, the corresponding in-progress entry is removed."""
        obs = real_command_audit_observer
        started = _make_cmd_gen_started_event(service_name="pico", phase="run")
        obs.on_command_generation_started(started)
        assert "pico_run" in obs.generation_in_progress

        generated = _make_cmd_generated_event(service_name="pico", phase="run")
        obs.on_command_generated(generated)
        assert "pico_run" not in obs.generation_in_progress

    def test_links_generation_info(self, real_command_audit_observer):
        """Generated record includes generation_info from the started event."""
        obs = real_command_audit_observer
        started = _make_cmd_gen_started_event(
            service_name="pico", phase="run", config={"port": 4433}
        )
        obs.on_command_generation_started(started)

        generated = _make_cmd_generated_event(
            service_name="pico", phase="run", command="./run"
        )
        obs.on_command_generated(generated)

        record = obs.command_history["pico_run"][0]
        assert record["generation_info"]["config"] == {"port": 4433}

    def test_multiple_commands_same_service_phase(self, real_command_audit_observer):
        """Multiple generated events for the same key append to the list."""
        obs = real_command_audit_observer
        for i in range(3):
            event = _make_cmd_generated_event(
                service_name="pico", phase="run", command=f"cmd-{i}"
            )
            obs.on_command_generated(event)

        assert len(obs.command_history["pico_run"]) == 3
        assert obs.command_history["pico_run"][2]["command"] == "cmd-2"

    def test_saves_audit_trail_to_disk(self, real_command_audit_observer):
        """Generated event triggers a save of the audit JSON to disk."""
        obs = real_command_audit_observer
        event = _make_cmd_generated_event(command="echo test")
        obs.on_command_generated(event)

        assert obs.audit_file.exists()
        data = json.loads(obs.audit_file.read_text())
        assert "command_history" in data
        assert "statistics" in data


# ===================================================================
# on_command_modified
# ===================================================================


class TestHandleCommandModified:
    """Test handling of CommandModifiedEvent."""

    def test_appends_modification_to_its_services_list(
        self, real_command_audit_observer
    ):
        """A modification is appended to its service's list, apart from records."""
        obs = real_command_audit_observer
        gen = _make_cmd_generated_event(
            service_name="pico", phase="run", command="./run.sh"
        )
        obs.on_command_generated(gen)

        mod = _make_cmd_modified_event(
            service_name="pico",
            phase="run",
            original_command="./run.sh",
            modified_command="strace ./run.sh",
            modifier="strace",
            test_name="t1",
        )
        obs.on_command_modified(mod)

        assert list(obs.modifications) == ["pico"]
        assert len(obs.modifications["pico"]) == 1
        m = obs.modifications["pico"][0]
        assert m["modifier"] == "strace"
        assert "phase" not in m
        assert m["test_name"] == "t1"
        assert m["original_command"] == "./run.sh"
        assert m["modified_command"] == "strace ./run.sh"
        assert "timestamp" in m
        assert "modifications" not in obs.command_history["pico_run"][0]

    def test_multiple_modifications(self, real_command_audit_observer):
        """Multiple modifications of one service stack up in its list, in order."""
        obs = real_command_audit_observer
        gen = _make_cmd_generated_event(
            service_name="pico", phase="run", command="./run.sh"
        )
        obs.on_command_generated(gen)

        for modifier in ["strace", "gperf", "wrapper"]:
            mod = _make_cmd_modified_event(
                service_name="pico",
                phase="run",
                modifier=modifier,
            )
            obs.on_command_modified(mod)

        modifiers = [m["modifier"] for m in obs.modifications["pico"]]
        assert modifiers == ["strace", "gperf", "wrapper"]

    def test_modification_with_details(self, real_command_audit_observer):
        """modification_details from the event are preserved."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )

        details = {"added_flags": ["-f", "-e trace=network"]}
        mod = _make_cmd_modified_event(
            service_name="pico",
            phase="run",
            modifier="strace",
            modification_details=details,
        )
        obs.on_command_modified(mod)

        assert obs.modifications["pico"][0]["modification_details"] == details

    def test_a_modification_of_a_service_with_no_record_is_kept_without_a_warning(
        self, real_command_audit_observer
    ):
        """Execution environments change commands before any record is sent."""
        obs = real_command_audit_observer
        levels = _Levels()
        obs.logger.addHandler(levels)
        old_level = obs.logger.level
        obs.logger.setLevel(logging.DEBUG)
        try:
            obs.on_command_modified(
                _make_cmd_modified_event(service_name="server", phase="run")
            )
        finally:
            obs.logger.removeHandler(levels)
            obs.logger.setLevel(old_level)

        assert obs.command_history == {}
        assert [m["modifier"] for m in obs.modifications["server"]] == ["strace"]
        assert logging.WARNING not in levels.levels
        data = json.loads(obs.audit_file.read_text())
        assert list(data["modifications"]) == ["server"]

    def test_modification_saves_audit_trail(self, real_command_audit_observer):
        """Modification triggers an audit trail save."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )
        # Remove the file to prove modification re-creates it
        obs.audit_file.unlink()

        obs.on_command_modified(
            _make_cmd_modified_event(service_name="pico", phase="run")
        )
        assert obs.audit_file.exists()


# ===================================================================
# on_config_generated
# ===================================================================


class TestHandleConfigGenerated:
    """Test handling of ConfigGeneratedEvent."""

    def test_stores_config_in_special_key(self, real_command_audit_observer):
        """Config events are stored under the 'config_generation' key."""
        obs = real_command_audit_observer
        event = _make_config_generated_event(
            config_type="docker-compose",
            config_path="/tmp/dc.yml",
            services_included=["picoquic", "aioquic"],
        )
        obs.on_config_generated(event)

        assert "config_generation" in obs.command_history
        assert len(obs.command_history["config_generation"]) == 1

    def test_config_record_fields(self, real_command_audit_observer):
        """Config record contains expected fields."""
        obs = real_command_audit_observer
        event = _make_config_generated_event(
            config_type="kubernetes",
            config_path="/tmp/k8s.yml",
            config_content="apiVersion: v1\nkind: Pod",
            services_included=["svc-a"],
        )
        obs.on_config_generated(event)

        record = obs.command_history["config_generation"][0]
        assert record["config_type"] == "kubernetes"
        assert record["config_path"] == "/tmp/k8s.yml"
        assert record["services_included"] == ["svc-a"]
        assert "timestamp" in record

    def test_config_content_preview_truncated(self, real_command_audit_observer):
        """Long config_content is truncated to 500 chars in the preview."""
        obs = real_command_audit_observer
        long_content = "x" * 1000
        event = _make_config_generated_event(config_content=long_content)
        obs.on_config_generated(event)

        record = obs.command_history["config_generation"][0]
        assert record["config_preview"] is not None
        assert len(record["config_preview"]) == 500

    def test_config_content_none_preview_none(self, real_command_audit_observer):
        """When config_content is None, config_preview is also None."""
        obs = real_command_audit_observer
        event = _make_config_generated_event(config_content=None)
        obs.on_config_generated(event)

        record = obs.command_history["config_generation"][0]
        assert record["config_preview"] is None

    def test_config_saves_audit_trail(self, real_command_audit_observer):
        """Config event triggers an audit trail save."""
        obs = real_command_audit_observer
        obs.on_config_generated(_make_config_generated_event())
        assert obs.audit_file.exists()


# ===================================================================
# _save_audit_trail
# ===================================================================


class TestSaveAuditTrail:
    """Test the audit trail persistence."""

    def test_audit_json_structure(self, real_command_audit_observer):
        """Saved JSON holds generated_at, command_history, modifications, statistics."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )

        data = json.loads(obs.audit_file.read_text())
        assert list(data) == [
            "generated_at",
            "command_history",
            "modifications",
            "statistics",
        ]
        assert data["modifications"] == {}

    def test_only_the_user_can_read_the_file(self, real_command_audit_observer):
        """Its commands are in clear text, so no other account may read them."""
        obs = real_command_audit_observer
        obs.on_command_generated(_make_cmd_generated_event())

        assert obs.audit_file.stat().st_mode & 0o777 == 0o600

    def test_audit_trail_survives_write_error(self, real_command_audit_observer):
        """If writing the audit file fails, the observer does not crash."""
        obs = real_command_audit_observer
        with patch("builtins.open", side_effect=PermissionError("denied")):
            # Should not raise
            obs._save_audit_trail()

    def test_a_shell_command_in_a_modification_is_written_as_its_text(
        self, real_command_audit_observer
    ):
        """A service's ShellCommand in the details is written as text, whole."""
        from panther.core.command_processor.models import ShellCommand

        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", command="./run.sh")
        )
        command = ShellCommand(command="cd /app;", is_critical=True)
        obs.on_command_modified(
            _make_cmd_modified_event(
                service_name="pico",
                modification_details={
                    "modifications": {"pre_run_cmds": {"original": [command]}}
                },
            )
        )

        data = json.loads(obs.audit_file.read_text())
        details = data["modifications"]["pico"][0]["modification_details"]
        assert details["modifications"]["pre_run_cmds"]["original"] == [str(command)]

    def test_audit_trail_updated_on_each_event(self, real_command_audit_observer):
        """Each generated event updates the audit file."""
        obs = real_command_audit_observer
        for i in range(3):
            obs.on_command_generated(
                _make_cmd_generated_event(
                    service_name=f"svc-{i}", phase="run", command=f"cmd-{i}"
                )
            )

        data = json.loads(obs.audit_file.read_text())
        # Each service+phase gets its own key
        assert len(data["command_history"]) == 3


# ===================================================================
# _calculate_statistics
# ===================================================================


class TestCalculateStatistics:
    """Test the statistics calculation."""

    def test_empty_statistics(self, real_command_audit_observer):
        """Empty observer returns zero statistics."""
        stats = real_command_audit_observer._calculate_statistics()
        assert stats["total_services"] == 0
        assert stats["total_commands"] == 0
        assert stats["total_modifications"] == 0

    def test_counts_services_and_commands(self, real_command_audit_observer):
        """Statistics count distinct services and total commands."""
        obs = real_command_audit_observer
        # 2 services, 3 commands total
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="aio", phase="setup")
        )

        stats = obs._calculate_statistics()
        assert stats["total_services"] == 2
        assert stats["total_commands"] == 3

    def test_counts_modifications(self, real_command_audit_observer):
        """Statistics count total modifications across all commands."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )
        obs.on_command_modified(
            _make_cmd_modified_event(
                service_name="pico", phase="run", modifier="strace"
            )
        )
        obs.on_command_modified(
            _make_cmd_modified_event(service_name="pico", phase="run", modifier="gperf")
        )

        stats = obs._calculate_statistics()
        assert stats["total_modifications"] == 2

    def test_modifications_by_type(self, real_command_audit_observer):
        """Statistics track modifications grouped by modifier name."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )
        obs.on_command_modified(
            _make_cmd_modified_event(
                service_name="pico", phase="run", modifier="strace"
            )
        )
        obs.on_command_modified(
            _make_cmd_modified_event(
                service_name="pico", phase="run", modifier="strace"
            )
        )
        obs.on_command_modified(
            _make_cmd_modified_event(service_name="pico", phase="run", modifier="gperf")
        )

        stats = obs._calculate_statistics()
        assert stats["modifications_by_type"]["strace"] == 2
        assert stats["modifications_by_type"]["gperf"] == 1

    def test_commands_by_phase(self, real_command_audit_observer):
        """Statistics track commands grouped by phase."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="setup")
        )
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="aio", phase="run")
        )

        stats = obs._calculate_statistics()
        assert stats["commands_by_phase"]["run"] == 2
        assert stats["commands_by_phase"]["setup"] == 1

    def test_excludes_config_generation_from_service_count(
        self, real_command_audit_observer
    ):
        """The 'config_generation' key is excluded from service count."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )
        obs.on_config_generated(_make_config_generated_event())

        stats = obs._calculate_statistics()
        assert stats["total_services"] == 1  # only pico, not config_generation

    def test_a_service_counts_once_across_its_phases(self, real_command_audit_observer):
        """A service with records in two phases counts as one service."""
        obs = real_command_audit_observer
        for phase in ("pre_compile", "run"):
            obs.on_command_generated(
                _make_cmd_generated_event(service_name="pico", phase=phase)
            )
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="aio", phase="run")
        )

        stats = obs.get_audit_summary()["statistics"]
        assert (stats["total_services"], stats["total_commands"]) == (2, 3)

    def test_a_service_with_only_modifications_counts(
        self, real_command_audit_observer
    ):
        """A service whose commands were only modified still counts as a service."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )
        obs.on_command_modified(
            _make_cmd_modified_event(service_name="aio", modifier="strace")
        )

        stats = obs.get_audit_summary()["statistics"]
        assert stats["total_services"] == 2


# ===================================================================
# get_audit_summary
# ===================================================================


class TestGetAuditSummary:
    """Test the get_audit_summary method."""

    def test_summary_contains_expected_keys(self, real_command_audit_observer):
        """Summary contains audit_file, statistics, and last_updated."""
        summary = real_command_audit_observer.get_audit_summary()
        assert "audit_file" in summary
        assert "statistics" in summary
        assert "last_updated" in summary

    def test_summary_audit_file_path(self, real_command_audit_observer):
        """Summary reports the correct audit file path."""
        obs = real_command_audit_observer
        summary = obs.get_audit_summary()
        assert summary["audit_file"] == str(obs.audit_file)

    def test_summary_statistics_reflect_state(self, real_command_audit_observer):
        """Summary statistics are calculated from current state."""
        obs = real_command_audit_observer
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run")
        )

        summary = obs.get_audit_summary()
        assert summary["statistics"]["total_services"] == 1
        assert summary["statistics"]["total_commands"] == 1


# ===================================================================
# on_event routing via ITypedObserver
# ===================================================================


class TestOnEventRouting:
    """Test event routing through ITypedObserver.on_event's typed table."""

    def test_on_event_routes_to_the_audit_handlers(self, real_command_audit_observer):
        """on_event reaches the observer's own on_* handler for each audited class."""
        obs = real_command_audit_observer

        assert obs.on_event(
            _make_cmd_gen_started_event(service_name="pico", phase="run")
        )
        assert "pico_run" in obs.generation_in_progress

        assert obs.on_event(
            _make_cmd_generated_event(
                service_name="pico", phase="run", command="./run.sh"
            )
        )
        assert "pico_run" not in obs.generation_in_progress
        assert obs.command_history["pico_run"][0]["command"] == "./run.sh"

        assert obs.on_event(
            _make_cmd_modified_event(
                service_name="pico",
                phase="run",
                original_command="./run.sh",
                modified_command="strace ./run.sh",
            )
        )
        assert obs.modifications["pico"][0]["modified_command"] == "strace ./run.sh"

        assert obs.on_event(_make_config_generated_event(services_included=["pico"]))
        assert len(obs.command_history["config_generation"]) == 1

    def test_direct_on_methods_work(self, real_command_audit_observer):
        """Calling the on_* methods directly processes events correctly."""
        obs = real_command_audit_observer
        obs.on_command_generation_started(
            _make_cmd_gen_started_event(service_name="pico", phase="run")
        )
        assert "pico_run" in obs.generation_in_progress

        obs.on_command_generated(
            _make_cmd_generated_event(
                service_name="pico", phase="run", command="./run.sh"
            )
        )
        assert "pico_run" in obs.command_history

    def test_is_interested_in_the_types_the_audited_events_carry(
        self, real_command_audit_observer
    ):
        """The event manager asks by type string: the four audited types pass."""
        obs = real_command_audit_observer
        events = [
            _make_cmd_gen_started_event(),
            _make_cmd_generated_event(),
            _make_cmd_modified_event(),
            _make_config_generated_event(),
        ]

        assert all(obs.is_interested(event.get_type()) for event in events)
        assert not obs.is_interested("test.completed")
        assert not obs.is_interested("service.error")

    def test_events_sent_through_the_event_manager_reach_the_audit_file(
        self, real_command_audit_observer
    ):
        """A registered observer writes command_audit.json from notified events."""
        from panther.core.observer.management.event_manager import EventManager

        EventManager.reset_instance()
        event_manager = EventManager.get_instance()
        obs = real_command_audit_observer
        try:
            event_manager.register_observer(obs)
            event_manager.notify(_make_cmd_gen_started_event(service_name="pico"))
            event_manager.notify(
                _make_cmd_generated_event(service_name="pico", command="./run.sh")
            )
            event_manager.notify(
                _make_cmd_modified_event(
                    service_name="pico",
                    original_command="./run.sh",
                    modified_command="strace ./run.sh",
                )
            )
            event_manager.notify(_make_config_generated_event())
        finally:
            EventManager.reset_instance()

        data = json.loads(obs.audit_file.read_text())
        record = data["command_history"]["pico_run"][0]
        assert record["command"] == "./run.sh"
        assert record["generation_info"]["service_name"] == "pico"
        assert data["modifications"]["pico"][0]["modifier"] == "strace"
        assert len(data["command_history"]["config_generation"]) == 1

    def test_unknown_event_does_not_crash(self, real_command_audit_observer):
        """An unrelated event type does not crash the observer via on_event."""
        from panther.core.events.service.events import ServiceStartedEvent

        obs = real_command_audit_observer
        event = ServiceStartedEvent(service_id="svc-1", service_name="pico")
        result = obs.on_event(event)
        # Base handler for ServiceStartedEvent returns True
        assert result is True
        assert obs.command_history == {}


# ===================================================================
# Integration: Full Workflow
# ===================================================================


class TestFullWorkflow:
    """Integration tests for complete command audit workflows."""

    def test_start_generate_modify_workflow(self, real_command_audit_observer):
        """Full lifecycle: started -> generated -> modified produces correct trail."""
        obs = real_command_audit_observer

        # Step 1: generation started
        obs.on_command_generation_started(
            _make_cmd_gen_started_event(
                service_name="picoquic",
                phase="run",
                config={"port": 4433},
            )
        )
        assert "picoquic_run" in obs.generation_in_progress

        # Step 2: command generated
        obs.on_command_generated(
            _make_cmd_generated_event(
                service_name="picoquic",
                phase="run",
                command="./picoquic -p 4433",
            )
        )
        assert "picoquic_run" not in obs.generation_in_progress
        assert len(obs.command_history["picoquic_run"]) == 1

        # Step 3: command modified by strace
        obs.on_command_modified(
            _make_cmd_modified_event(
                service_name="picoquic",
                phase="run",
                original_command="./picoquic -p 4433",
                modified_command="strace -f ./picoquic -p 4433",
                modifier="strace",
            )
        )

        record = obs.command_history["picoquic_run"][0]
        assert record["command"] == "./picoquic -p 4433"
        assert record["generation_info"]["config"] == {"port": 4433}
        assert [m["modifier"] for m in obs.modifications["picoquic"]] == ["strace"]

    def test_multi_service_multi_phase_workflow(self, real_command_audit_observer):
        """Multiple services and phases are tracked independently."""
        obs = real_command_audit_observer

        services = [
            ("picoquic", "setup", "make"),
            ("picoquic", "run", "./run.sh"),
            ("aioquic", "setup", "pip install ."),
            ("aioquic", "run", "python server.py"),
        ]

        for svc, phase, cmd in services:
            obs.on_command_generation_started(
                _make_cmd_gen_started_event(service_name=svc, phase=phase)
            )
            obs.on_command_generated(
                _make_cmd_generated_event(service_name=svc, phase=phase, command=cmd)
            )

        assert len(obs.command_history) == 4
        assert obs.command_history["picoquic_run"][0]["command"] == "./run.sh"
        assert obs.command_history["aioquic_setup"][0]["command"] == "pip install ."

        stats = obs._calculate_statistics()
        assert stats["total_services"] == 2
        assert stats["total_commands"] == 4
        assert stats["commands_by_phase"]["setup"] == 2
        assert stats["commands_by_phase"]["run"] == 2

    def test_workflow_with_config_generation(self, real_command_audit_observer):
        """Workflow including config generation event."""
        obs = real_command_audit_observer

        # Generate commands for services
        obs.on_command_generated(
            _make_cmd_generated_event(
                service_name="picoquic", phase="run", command="./run.sh"
            )
        )
        obs.on_command_generated(
            _make_cmd_generated_event(
                service_name="aioquic", phase="run", command="python srv.py"
            )
        )

        # Generate the final config
        obs.on_config_generated(
            _make_config_generated_event(
                config_type="docker-compose",
                config_path="/tmp/dc.yml",
                services_included=["picoquic", "aioquic"],
            )
        )

        # Verify audit file
        data = json.loads(obs.audit_file.read_text())
        assert "picoquic_run" in data["command_history"]
        assert "aioquic_run" in data["command_history"]
        assert "config_generation" in data["command_history"]
        assert data["statistics"]["total_services"] == 2

    def test_performance_with_many_events(self, real_command_audit_observer):
        """Observer handles a large number of events without excessive slowdown."""
        import time

        obs = real_command_audit_observer

        start = time.time()
        for i in range(100):
            obs.on_command_generated(
                _make_cmd_generated_event(
                    service_name=f"svc-{i % 10}",
                    phase=f"phase-{i % 3}",
                    command=f"command-{i}",
                )
            )
        elapsed = time.time() - start

        # Should complete reasonably quickly (generous limit for CI)
        assert elapsed < 5.0
        stats = obs._calculate_statistics()
        assert stats["total_commands"] == 100


# ===================================================================
# Edge Cases and Error Handling
# ===================================================================


class TestEdgeCases:
    """Test edge cases and error resilience."""

    def test_generated_without_prior_started(self, real_command_audit_observer):
        """Generated event works even without a prior started event."""
        obs = real_command_audit_observer
        event = _make_cmd_generated_event(
            service_name="pico", phase="run", command="./run.sh"
        )
        obs.on_command_generated(event)

        record = obs.command_history["pico_run"][0]
        assert record["generation_info"] == {}  # no started event was recorded

    def test_empty_service_name_in_event(self, real_command_audit_observer):
        """Events with empty service_name are handled (key becomes '_phase')."""
        obs = real_command_audit_observer
        event = _make_cmd_generated_event(service_name="", phase="run", command="echo")
        obs.on_command_generated(event)
        assert "_run" in obs.command_history

    def test_special_characters_in_command(self, real_command_audit_observer):
        """Commands with special characters are stored correctly."""
        obs = real_command_audit_observer
        cmd = "bash -c \"echo 'hello world' && exit 0\""
        obs.on_command_generated(
            _make_cmd_generated_event(service_name="pico", phase="run", command=cmd)
        )
        assert obs.command_history["pico_run"][0]["command"] == cmd

    def test_very_long_command_stored(self, real_command_audit_observer):
        """Very long commands are stored in full (no truncation in history)."""
        obs = real_command_audit_observer
        long_cmd = "x" * 10000
        obs.on_command_generated(
            _make_cmd_generated_event(
                service_name="pico", phase="run", command=long_cmd
            )
        )
        assert obs.command_history["pico_run"][0]["command"] == long_cmd

    def test_command_type_stored(self, real_command_audit_observer):
        """command_type field from event is stored in the record."""
        obs = real_command_audit_observer
        event = _make_cmd_generated_event(
            service_name="pico",
            phase="run",
            command="./run.sh",
            command_type="shell",
        )
        obs.on_command_generated(event)
        assert obs.command_history["pico_run"][0]["command_type"] == "shell"


# ===================================================================
# The experiment's audit observer
# ===================================================================


@contextmanager
def _mock_docker(client):
    """Keep every Docker call on a mock client."""
    errors = MagicMock()
    for name in ("DockerException", "ImageNotFound", "NotFound", "APIError"):
        setattr(errors, name, type(name, (Exception,), {}))
    with patch("panther.core.docker_builder.docker_builder.docker") as docker_mod:
        docker_mod.from_env.return_value = client
        docker_mod.errors = errors
        yield


def _experiment_config(tmp_path, audit_enabled=True):
    """Return a config whose outputs go under tmp_path."""
    from panther.config.core.models.global_config import GlobalConfig

    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    config.observers.command_audit.enabled = audit_enabled
    return config


def _send_commands(manager, service_name, command):
    """Send one service's generated and modified command as a run sends them."""
    from panther.core.events.environment.emitter import EnvironmentEventEmitter
    from panther.core.events.service.emitter import ServiceEventEmitter

    service_emitter = ServiceEventEmitter(manager.event_manager)
    service_emitter.emit_command_generation_started(
        service_id=service_name, service_name=service_name, phase="run"
    )
    service_emitter.emit_command_generated(
        service_id=service_name,
        service_name=service_name,
        phase="run",
        command=command,
    )
    EnvironmentEventEmitter(manager.event_manager).emit_command_modified(
        service_id=f"strace_{service_name}_strace_wrapper",
        service_name=service_name,
        phase="run",
        original_command=command,
        modified_command=f"strace {command}",
        modifier="strace",
    )


class TestTheExperimentsAuditObserver:
    """The experiment registers the audit observer and it writes its file."""

    def test_an_experiment_writes_its_commands_to_command_audit_json(
        self, tmp_path, mock_docker_client
    ):
        """The commands a run sends land in <experiment dir>/command_audit.json."""
        from panther.core.experiment_manager import ExperimentManager
        from panther.core.observer.management.event_manager import EventManager

        EventManager.reset_instance()
        with _mock_docker(mock_docker_client):
            with ExperimentManager(
                global_config=_experiment_config(tmp_path), experiment_name="audit"
            ) as manager:
                assert manager.event_manager.has_observer("experiment_command_audit")
                _send_commands(manager, "pico", "./run.sh")
                experiment_dir = Path(manager.experiment_dir)
        assert not manager.event_manager.has_observer("experiment_command_audit")
        EventManager.reset_instance()

        data = json.loads((experiment_dir / "command_audit.json").read_text())
        record = data["command_history"]["pico_run"][0]
        assert record["command"] == "./run.sh"
        modification = data["modifications"]["pico"][0]
        assert modification["modified_command"] == "strace ./run.sh"

    def test_command_audit_enabled_false_registers_no_audit_observer(
        self, tmp_path, mock_docker_client
    ):
        """With observers.command_audit.enabled false no audit file is written."""
        from panther.core.experiment_manager import ExperimentManager
        from panther.core.observer.management.event_manager import EventManager

        EventManager.reset_instance()
        with _mock_docker(mock_docker_client):
            with ExperimentManager(
                global_config=_experiment_config(tmp_path, audit_enabled=False),
                experiment_name="no_audit",
            ) as manager:
                assert not manager.event_manager.has_observer(
                    "experiment_command_audit"
                )
                _send_commands(manager, "pico", "./run.sh")
                experiment_dir = Path(manager.experiment_dir)
        EventManager.reset_instance()

        assert not (experiment_dir / "command_audit.json").exists()

    def test_the_audit_is_off_by_default(self, tmp_path, mock_docker_client):
        """A default config registers no audit observer and writes no audit file."""
        from panther.config.core.models.global_config import GlobalConfig
        from panther.core.experiment_manager import ExperimentManager
        from panther.core.observer.management.event_manager import EventManager

        config = GlobalConfig()
        config.paths.output_dir = str(tmp_path / "outputs")
        assert config.observers.command_audit.enabled is False

        EventManager.reset_instance()
        with _mock_docker(mock_docker_client):
            with ExperimentManager(
                global_config=config, experiment_name="default_audit"
            ) as manager:
                assert not manager.event_manager.has_observer(
                    "experiment_command_audit"
                )
                _send_commands(manager, "pico", "./run.sh")
                experiment_dir = Path(manager.experiment_dir)
        EventManager.reset_instance()

        assert not (experiment_dir / "command_audit.json").exists()

    def test_an_audit_observer_that_cannot_be_built_does_not_stop_the_experiment(
        self, tmp_path, mock_docker_client
    ):
        """As the other optional observers, a failed audit registration only warns."""
        from panther.core.experiment_manager import ExperimentManager
        from panther.core.observer.management.event_manager import EventManager

        EventManager.reset_instance()
        with (
            _mock_docker(mock_docker_client),
            patch(
                "panther.core.experiment_observer.CommandAuditObserver",
                side_effect=OSError("read-only file system"),
            ),
        ):
            with ExperimentManager(
                global_config=_experiment_config(tmp_path), experiment_name="bad_audit"
            ) as manager:
                assert not manager.event_manager.has_observer(
                    "experiment_command_audit"
                )
                assert manager.event_manager.has_observer("experiment_logger")
        EventManager.reset_instance()

    def test_two_experiments_in_one_process_each_write_their_own_file(
        self, tmp_path, mock_docker_client
    ):
        """Cleanup releases the first's observer, so the second writes its own."""
        from panther.core.experiment_manager import ExperimentManager
        from panther.core.observer.management.event_manager import EventManager

        EventManager.reset_instance()
        directories = []
        with _mock_docker(mock_docker_client):
            for name, service in (("first", "alpha"), ("second", "beta")):
                with ExperimentManager(
                    global_config=_experiment_config(tmp_path), experiment_name=name
                ) as manager:
                    _send_commands(manager, service, f"./{service}.sh")
                    directories.append(Path(manager.experiment_dir))
        EventManager.reset_instance()

        first, second = (
            json.loads((directory / "command_audit.json").read_text())
            for directory in directories
        )
        assert directories[0] != directories[1]
        assert list(first["command_history"]) == ["alpha_run"]
        assert list(second["command_history"]) == ["beta_run"]


class _Levels(logging.Handler):
    """Keep the level of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.levels = []

    def emit(self, record):
        self.levels.append(record.levelno)


class TestAuditLinesAreDebug:
    """The per-event audit lines are DEBUG: the audit itself is command_audit.json."""

    def test_each_audited_event_logs_at_debug_only(self, tmp_path):
        """No audited event writes an INFO line on the console or experiment.log."""
        observer = _make_observer(tmp_path)
        levels = _Levels()
        observer.logger.addHandler(levels)
        old_level = observer.logger.level
        observer.logger.setLevel(logging.DEBUG)
        try:
            observer.on_command_generation_started(_make_cmd_gen_started_event())
            observer.on_command_generated(_make_cmd_generated_event())
            observer.on_command_modified(_make_cmd_modified_event())
            observer.on_config_generated(
                _make_config_generated_event(services_included=["picoquic"])
            )
        finally:
            observer.logger.removeHandler(levels)
            observer.logger.setLevel(old_level)

        assert levels.levels, "the four handlers logged nothing"
        assert set(levels.levels) == {logging.DEBUG}


class _Lines(logging.Handler):
    """Keep the message of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@contextmanager
def _debug_lines(observer):
    """Collect the observer's DEBUG lines, then restore its logger."""
    lines = _Lines()
    observer.logger.addHandler(lines)
    old_level = observer.logger.level
    observer.logger.setLevel(logging.DEBUG)
    try:
        yield lines.lines
    finally:
        observer.logger.removeHandler(lines)
        observer.logger.setLevel(old_level)


SECRET_COMMAND = "server --password hunter2 --port 4443"
LIST_COMMAND = ["server", "--password", "hunter2", "--port", "4443"]


class TestAuditLinesMaskSecrets:
    """The DEBUG lines mask a command's secrets; command_audit.json keeps them."""

    def test_a_generated_commands_line_masks_its_password(self, tmp_path):
        """The 'Command generated' line names the command without the password."""
        observer = _make_observer(tmp_path)

        with _debug_lines(observer) as lines:
            observer.on_command_generated(
                _make_cmd_generated_event(command=SECRET_COMMAND)
            )

        generated = [line for line in lines if line.startswith("Command generated")]
        assert len(generated) == 1
        assert "--port 4443" in generated[0]
        assert "hunter2" not in generated[0]

    def test_a_modified_commands_line_masks_its_password(self, tmp_path):
        """The 'Command modified' line shows neither side's password."""
        observer = _make_observer(tmp_path)

        with _debug_lines(observer) as lines:
            observer.on_command_modified(
                _make_cmd_modified_event(
                    original_command=SECRET_COMMAND,
                    modified_command=f"strace {SECRET_COMMAND}",
                )
            )

        modified = [line for line in lines if line.startswith("Command modified")]
        assert len(modified) == 1
        assert "strace" in modified[0]
        assert "hunter2" not in modified[0]

    def test_the_audit_file_keeps_the_raw_commands(self, tmp_path):
        """command_audit.json holds the commands as they were sent."""
        observer = _make_observer(tmp_path)

        observer.on_command_generated(_make_cmd_generated_event(command=SECRET_COMMAND))
        observer.on_command_modified(
            _make_cmd_modified_event(
                original_command=SECRET_COMMAND,
                modified_command=f"strace {SECRET_COMMAND}",
            )
        )

        data = json.loads(observer.audit_file.read_text())
        assert data["command_history"]["picoquic_run"][0]["command"] == SECRET_COMMAND
        modification = data["modifications"]["picoquic"][0]
        assert modification["original_command"] == SECRET_COMMAND
        assert modification["modified_command"] == f"strace {SECRET_COMMAND}"

    def test_a_modification_without_commands_is_logged_and_saved(self, tmp_path):
        """A modification whose commands are None is still logged and written."""
        observer = _make_observer(tmp_path)

        with _debug_lines(observer) as lines:
            observer.on_command_modified(
                _make_cmd_modified_event(original_command=None, modified_command=None)
            )

        assert [line for line in lines if line.startswith("Command modified")]
        data = json.loads(observer.audit_file.read_text())
        assert data["modifications"]["picoquic"][0]["original_command"] is None

    def test_a_generated_list_command_is_logged_and_saved(self, tmp_path):
        """A generated list command is logged joined and masked, and saved."""
        observer = _make_observer(tmp_path)

        with _debug_lines(observer) as lines:
            handled = observer.on_command_generated(
                _make_cmd_generated_event(command=LIST_COMMAND)
            )

        assert handled is True
        generated = [line for line in lines if line.startswith("Command generated")]
        assert len(generated) == 1
        assert "server --password" in generated[0]
        assert "--port 4443" in generated[0]
        assert "hunter2" not in generated[0]
        data = json.loads(observer.audit_file.read_text())
        assert data["command_history"]["picoquic_run"][0]["command"] == LIST_COMMAND

    def test_a_modified_list_command_is_logged_and_saved(self, tmp_path):
        """A modification of list commands is logged joined and masked, and saved."""
        observer = _make_observer(tmp_path)
        modified_command = ["strace", *LIST_COMMAND]

        with _debug_lines(observer) as lines:
            handled = observer.on_command_modified(
                _make_cmd_modified_event(
                    original_command=LIST_COMMAND, modified_command=modified_command
                )
            )

        assert handled is True
        modified = [line for line in lines if line.startswith("Command modified")]
        assert len(modified) == 1
        assert "strace server --password" in modified[0]
        assert "hunter2" not in modified[0]
        modification = json.loads(observer.audit_file.read_text())["modifications"][
            "picoquic"
        ][0]
        assert modification["original_command"] == LIST_COMMAND
        assert modification["modified_command"] == modified_command


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

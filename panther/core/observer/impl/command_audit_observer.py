"""Command Audit Observer.

This observer records the command events of an experiment in its
``command_audit.json``: each command a service generates or its entrypoint
receives, each execution-environment modification of a service's commands, and
each configuration file rendered.
"""

import json
import logging
import os
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Dict, List

from panther.core.command_processor.utils.summarizer import CommandSummarizer
from panther.core.events.service.events import (
    CommandGeneratedEvent,
    CommandGenerationStartedEvent,
    CommandModifiedEvent,
    ConfigGeneratedEvent,
)
from panther.core.observer.base.typed_observer_interface import ITypedObserver


def _command_text(command: Any) -> str:
    """Return a command as the text a log line summarizes.

    A list or tuple is joined by spaces, so that the summarizer masks
    ``--password value`` in it as in a command string. None gives ``""``, and
    any other value its text.
    """
    if command is None:
        return ""
    if isinstance(command, str):
        return command
    if isinstance(command, (list, tuple)):
        return " ".join(str(part) for part in command)
    return str(command)


class CommandAuditObserver(ITypedObserver):
    """Observer that records command generation and modification events.

    This observer maintains an audit trail of:
    - Command records, keyed ``<service>_<phase>``: the commands as a service
      generated them (``command_type`` None) and as its entrypoint receives
      them (``command_type`` ``"final"``), each with the test it belongs to
    - Command modifications by execution environments, listed per service
    - Final configuration generation

    The trail keeps each command as it was sent. The DEBUG lines of a generated
    or modified command show it through
    ``CommandSummarizer.summarize_single_command``, masked and cut; a list or
    tuple command is shown with its items joined by spaces, any other command
    that is not a str as its text, and None as an empty one.

    The audit trail is useful for:
    - Debugging command issues
    - Understanding how execution environments modify commands
    - Reproducing exact command sequences
    """

    #: The event types (``BaseEvent.get_type()``) the audited events carry.
    AUDITED_EVENT_TYPES = frozenset(
        {
            "service.preparation_started",
            "service.preparation_completed",
            "service.command_modified",
            "service.config_generated",
        }
    )

    def __init__(self, output_dir: Path):
        """Initialize the command audit observer.

        Args:
            output_dir: Directory to store audit logs
        """
        super().__init__()
        self.logger = logging.getLogger(self.__class__.__name__)
        self.output_dir = Path(output_dir)
        self.audit_file = self.output_dir / "command_audit.json"

        # Track command history
        self.command_history: Dict[str, List[Dict[str, Any]]] = {}
        self.generation_in_progress: Dict[str, Dict[str, Any]] = {}
        # Execution-environment modifications, by service name
        self.modifications: Dict[str, List[Dict[str, Any]]] = {}

        # Ensure output directory exists
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def is_interested(self, event_type: str) -> bool:
        """Check whether an event type can carry one of the audited events.

        The event manager asks by type string (``BaseEvent.get_type()``); the
        typed table then picks the handler by class, so a type shared with
        other classes, such as ``service.preparation_started``, reaches only
        the default handler for those.

        Args:
            event_type: The event's type string.

        Returns:
            True for the types the four audited event classes carry.
        """
        return event_type in self.AUDITED_EVENT_TYPES

    def on_command_generation_started(
        self, event: CommandGenerationStartedEvent
    ) -> bool:
        """Handle command generation started event."""
        service_id = f"{event.data.get('service_name', 'unknown')}_{event.data.get('phase', 'unknown')}"

        self.generation_in_progress[service_id] = {
            "service_name": event.data.get("service_name"),
            "phase": event.data.get("phase"),
            "started_at": datetime.now().isoformat(),
            "config": event.data.get("config", {}),
        }

        self.logger.debug(
            "Command generation started for %s in phase %s",
            event.data.get("service_name"),
            event.data.get("phase"),
        )
        return True

    def on_command_generated(self, event: CommandGeneratedEvent) -> bool:
        """Handle command generated event."""
        service_id = f"{event.data.get('service_name', 'unknown')}_{event.data.get('phase', 'unknown')}"

        # Initialize history for this service if needed
        if service_id not in self.command_history:
            self.command_history[service_id] = []

        # Create command record
        command_record = {
            "timestamp": datetime.now().isoformat(),
            "service_name": event.data.get("service_name"),
            "phase": event.data.get("phase"),
            "command": event.data.get("command"),
            "command_type": event.data.get("command_type"),
            "test_name": event.data.get("test_name"),
            "generation_info": self.generation_in_progress.get(service_id, {}),
        }

        self.command_history[service_id].append(command_record)

        # Clear generation in progress
        self.generation_in_progress.pop(service_id, None)

        self.logger.debug(
            "Command generated for %s in phase %s: %s",
            event.data.get("service_name"),
            event.data.get("phase"),
            CommandSummarizer.summarize_single_command(
                _command_text(event.data.get("command")), 100
            ),
        )

        self._save_audit_trail()
        return True

    def on_command_modified(self, event: CommandModifiedEvent) -> bool:
        """Handle command modified event.

        The modification is appended to its service's list in the trail's
        ``modifications``, whether or not the service has a command record yet.
        """
        service_name = event.data.get("service_name", "unknown")

        modification = {
            "timestamp": datetime.now().isoformat(),
            "test_name": event.data.get("test_name"),
            "modifier": event.data.get("modifier"),
            "original_command": event.data.get("original_command"),
            "modified_command": event.data.get("modified_command"),
            "modification_details": event.data.get("modification_details", {}),
        }
        self.modifications.setdefault(service_name, []).append(modification)

        self.logger.debug(
            "Command modified for %s by %s: %s -> %s",
            service_name,
            event.data.get("modifier"),
            CommandSummarizer.summarize_single_command(
                _command_text(event.data.get("original_command")), 50
            ),
            CommandSummarizer.summarize_single_command(
                _command_text(event.data.get("modified_command")), 50
            ),
        )

        self._save_audit_trail()
        return True

    def on_config_generated(self, event: ConfigGeneratedEvent) -> bool:
        """Handle configuration generated event."""
        config_record = {
            "timestamp": datetime.now().isoformat(),
            "config_type": event.data.get("config_type"),
            "config_path": event.data.get("config_path"),
            "services_included": event.data.get("services_included", []),
            "config_preview": (
                event.data.get("config_content", "")[:500]
                if event.data.get("config_content")
                else None
            ),
        }

        # Store config generation separately
        if "config_generation" not in self.command_history:
            self.command_history["config_generation"] = []

        self.command_history["config_generation"].append(config_record)

        self.logger.debug(
            "Configuration generated: %s at %s for services: %s",
            event.data.get("config_type"),
            event.data.get("config_path"),
            ", ".join(event.data.get("services_included", [])),
        )

        self._save_audit_trail()
        return True

    def _save_audit_trail(self) -> None:
        """Save the complete audit trail to disk.

        A value JSON cannot hold, such as a service's ShellCommand, is written as
        its text. The whole trail is built before the file is opened, so a failure
        leaves the last trail written in place.
        """
        try:
            audit_data = {
                "generated_at": datetime.now().isoformat(),
                "command_history": self.command_history,
                "modifications": self.modifications,
                "statistics": self._calculate_statistics(),
            }
            text = json.dumps(audit_data, indent=2, default=str)

            # The commands are in clear text, so the file is the user's alone
            with open(self.audit_file, "w", opener=partial(os.open, mode=0o600)) as f:
                f.write(text)

            self.logger.debug("Audit trail saved to %s", self.audit_file)

        except Exception as e:
            self.logger.error("Failed to save audit trail: %s", e)

    def _calculate_statistics(self) -> Dict[str, Any]:
        """Calculate statistics about command generation.

        ``total_services`` counts distinct services: the service of every command
        record, and every service with a modification, so a service with records
        in several phases counts once.

        Returns:
            The trail's statistics.
        """
        services = {
            record.get("service_name")
            for service_id, records in self.command_history.items()
            if service_id != "config_generation"
            for record in records
        }
        services.update(self.modifications)
        stats = {
            "total_services": len(services),
            "total_commands": sum(
                len(cmds)
                for k, cmds in self.command_history.items()
                if k != "config_generation"
            ),
            "total_modifications": sum(
                len(mods) for mods in self.modifications.values()
            ),
            "modifications_by_type": {},
            "commands_by_phase": {},
        }

        # Track modifications by type
        for mods in self.modifications.values():
            for mod in mods:
                modifier = mod.get("modifier", "unknown")
                stats["modifications_by_type"][modifier] = (
                    stats["modifications_by_type"].get(modifier, 0) + 1
                )

        for service_id, commands in self.command_history.items():
            if service_id == "config_generation":
                continue

            for cmd in commands:
                # Track commands by phase
                phase = cmd.get("phase", "unknown")
                stats["commands_by_phase"][phase] = (
                    stats["commands_by_phase"].get(phase, 0) + 1
                )

        return stats

    def get_audit_summary(self) -> Dict[str, Any]:
        """Get a summary of the audit trail."""
        return {
            "audit_file": str(self.audit_file),
            "statistics": self._calculate_statistics(),
            "last_updated": datetime.now().isoformat(),
        }

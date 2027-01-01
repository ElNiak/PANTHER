"""Command Modification Mixin.

Provides ``CommandModificationMixin`` for standardized, event-tracked
command modification in execution environments.  Designed to be mixed into
environment classes that expose ``self.env_sub_type``, ``self.logger`` and an
``EnvironmentEventEmitter`` as ``self.environment_emitter`` or
``self.event_emitter`` (execution environments hold ``self.event_emitter``).
"""

import logging
from typing import TYPE_CHECKING, Any, Dict, Iterable

from panther.core.command_processor.utils.summarizer import masked_command_text

if TYPE_CHECKING:
    from panther.plugins.services.services_interface import IServiceManager


def _describe_commands(state: Dict[str, Any], keys: Iterable[str]) -> str:
    """Render the given keys of a command state as one line of text.

    Args:
        state: Command state, keyed like ``run_cmd`` (``pre_run_cmds`` and so on)
        keys: The keys to render, in order

    Returns:
        ``key=value`` pairs joined by ``"; "``, a missing key rendering as None
    """
    return "; ".join(f"{key}={state.get(key)!r}" for key in keys)


class CommandModificationMixin:
    """Mixin for standardized command modification in execution environments.

    Applies pre/post-run command injections and environment-variable updates
    to a service's ``run_cmd`` dictionary, emitting modification-started,
    modification-completed and command-modified events for observability.

    Supported modification keys:
        - ``pre_run_cmds``  -- appended to existing pre-run command list.
        - ``post_run_cmds`` -- appended to existing post-run command list.
        - ``environment``   -- merged into ``run_cmd.command_env``.
    """

    def modify_service_commands(
        self,
        service: "IServiceManager",
        modification_type: str,
        modifications: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Modify service commands with proper event emission.

        Each call emits an environment modification started event, an
        environment modification completed event and a command modified event.
        Their ids name the environment, the service and the modification type,
        so the two calls ``build_and_apply`` makes for one service (wrapper,
        then post-processing) are distinct events. The command modified event
        names the test the service's ``get_test_context()`` returns, or None
        when the service has no such method.

        Args:
            service: Service manager instance
            modification_type: Type of modification (e.g., 'strace_wrapper')
            modifications: Dictionary of modifications to apply

        Returns:
            Dictionary of applied modifications
        """
        service_name = getattr(service, "service_name", service.__class__.__name__)
        shown = (
            masked_command_text(modifications)
            if self.logger.isEnabledFor(logging.INFO)
            else ""
        )
        self.logger.info(
            f"Modifying service {service_name} command with {modification_type} modifications: {shown}"
        )
        self.logger.debug(
            f"CommandModificationMixin.modify_service_commands called for {service_name}"
        )
        self.logger.debug(
            f"Modification type: {modification_type}, Modifications: {shown}"
        )

        emitter = getattr(self, "environment_emitter", None) or getattr(
            self, "event_emitter", None
        )
        environment_id = f"{self.env_sub_type}_{service_name}_{modification_type}"

        # Emit start event
        if emitter:
            emitter.emit_environment_modification_started(
                environment_id=environment_id,
                environment_name=self.env_sub_type,
                environment_type="execution",
                target_service=service_name,
                modification_type=modification_type,
            )

        # Store original state
        original_state = {}

        applied_modifications = {}
        debug = self.logger.isEnabledFor(logging.DEBUG)

        for key, value in modifications.items():
            if key == "pre_run_cmds":
                # Store original state
                original_state["pre_run_cmds"] = service.run_cmd.get(
                    "pre_run_cmds", []
                ).copy()
                if debug:
                    self.logger.debug(
                        "Original pre_run_cmds: %s",
                        masked_command_text(original_state["pre_run_cmds"]),
                    )
                    self.logger.debug("Adding commands: %s", masked_command_text(value))
                # Apply modification
                current_cmds = service.run_cmd.get("pre_run_cmds", [])
                if debug:
                    self.logger.debug(
                        "Current commands before append: %s",
                        masked_command_text(current_cmds),
                    )
                service.run_cmd["pre_run_cmds"] = current_cmds + value
                if debug:
                    self.logger.debug(
                        "Commands after append: %s",
                        masked_command_text(service.run_cmd["pre_run_cmds"]),
                    )
                applied_modifications["pre_run_cmds"] = service.run_cmd["pre_run_cmds"]

            elif key == "post_run_cmds":
                # Store original state
                original_state["post_run_cmds"] = service.run_cmd.get(
                    "post_run_cmds", []
                ).copy()
                # Apply modification
                service.run_cmd["post_run_cmds"] = (
                    service.run_cmd.get("post_run_cmds", []) + value
                )
                applied_modifications["post_run_cmds"] = service.run_cmd[
                    "post_run_cmds"
                ]

            elif key == "environment":
                # Ensure nested structure exists
                if "run_cmd" not in service.run_cmd:
                    service.run_cmd["run_cmd"] = {}
                if "command_env" not in service.run_cmd["run_cmd"]:
                    service.run_cmd["run_cmd"]["command_env"] = {}

                # Store original state
                original_state["environment"] = service.run_cmd["run_cmd"][
                    "command_env"
                ].copy()
                # Apply modification
                service.run_cmd["run_cmd"]["command_env"].update(value)
                applied_modifications["environment"] = service.run_cmd["run_cmd"][
                    "command_env"
                ]

        # Log the modifications
        if hasattr(self, "logger"):
            self.logger.debug(
                f"Applied {modification_type} modifications to {service_name}"
            )
            if debug:
                for key, value in applied_modifications.items():
                    self.logger.debug("  %s: %s", key, masked_command_text(value))

        # Emit completion event
        if emitter:
            changes = {
                k: {
                    "original": original_state.get(k, {}),
                    "modified": applied_modifications.get(k, {}),
                }
                for k in modifications
            }
            emitter.emit_environment_modification_completed(
                environment_id=environment_id,
                environment_name=self.env_sub_type,
                environment_type="execution",
                modifications=changes,
                modification_summary=f"Applied {modification_type} modifications",
            )
            emitter.emit_command_modified(
                service_id=environment_id,
                service_name=service_name,
                phase="run",
                original_command=_describe_commands(original_state, modifications),
                modified_command=_describe_commands(
                    applied_modifications, modifications
                ),
                modifier=self.env_sub_type,
                modification_details={
                    "modification_type": modification_type,
                    "modifications": changes,
                },
                test_name=getattr(service, "get_test_context", lambda: None)(),
            )

        return applied_modifications

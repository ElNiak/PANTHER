"""Methods for IEnvironmentPlugin to emit standardized events."""

import logging
from typing import Any, Dict, Iterable, Optional


def _error_told(details: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return the error's text among the details of a failure, None without one.

    ``error_message`` is read first, then ``error``.
    """
    for key in ("error_message", "error"):
        told = (details or {}).get(key)
        if told is not None:
            return str(told)
    return None


def failure_text(error: BaseException, logger: logging.Logger) -> str:
    """Return the text of the error that ended a set-up.

    Args:
        error: What ended the set-up.
        logger: Where a text that cannot be made is noted, at DEBUG.

    Returns:
        The error's text, or its class name when it has none or its text cannot
        be made.
    """
    try:
        text = str(error)
    except Exception as e:
        logger.debug(
            "The text of a set-up's %s cannot be made: %s",
            type(error).__name__,
            type(e).__name__,
        )
        text = ""
    return text or type(error).__name__


def setup_failure_was_sent(message: str, environments: Iterable[Any]) -> bool:
    """Tell whether an environment sent this failure of a set-up already.

    One error can end the set-up of an execution environment, of the network
    environment and of the test in turn. The first of them that sends it keeps
    the event.

    Args:
        message: The text of the error that ended the set-up.
        environments: The environments that took part in it.

    Returns:
        True when one of them sent its setup failed event with that text.
    """
    return any(
        getattr(environment, "setup_failure_sent", None) == message
        for environment in environments or ()
    )


class EnvironmentPluginEventMixin:
    """Mixin providing standardized event emission methods for environment plugins.

    This class extends IEnvironmentPlugin with helper methods to emit standard events.

    Attributes:
        setup_failure_sent: The error's text that the setup failed event of the
            last set-up was sent with; None when none was sent.
    """

    setup_failure_sent: Optional[str] = None

    def notify_environment_setup_started(
        self, details: Optional[Dict[str, Any]] = None
    ):
        """Notify that environment setup has started using the event emitter.

        Args:
            details: Additional details about the setup
        """
        self.setup_failure_sent = None
        if hasattr(self, "event_emitter") and self.event_emitter:
            # Generate environment ID and name
            env_type = getattr(self, "env_type", "unknown")
            env_subtype = getattr(self, "env_sub_type", "")
            environment_type = f"{env_type}_{env_subtype}".rstrip("_")
            environment_name = getattr(self, "env_name", self.__class__.__name__)
            environment_id = f"{environment_type}_{environment_name}"

            self.event_emitter.emit_environment_setup_started(
                environment_id=environment_id,
                environment_name=environment_name,
                environment_type=environment_type,
                setup_config=details,
            )

    def notify_environment_initialized(
        self,
        duration_seconds: float,
        details: Optional[Dict[str, Any]] = None,
        environment_id: Optional[str] = None,
        environment_name: Optional[str] = None,
        environment_type: Optional[str] = None,
    ):
        """Notify that environment has been initialized using the event emitter.

        A caller that reported the initialization as started passes the same
        id, name and type here, so that the started and completed events pair.

        Args:
            duration_seconds: Time the initialization took, in seconds
            details: Additional details about the initialization
            environment_id: The environment's id; defaults to
                ``"<environment_type>_<environment_name>"``
            environment_name: The environment's name; defaults to the
                plugin's ``env_name``, else its class name
            environment_type: The environment's type; defaults to
                ``"{network|execution}_<env_sub_type>"``
        """
        if hasattr(self, "event_emitter") and self.event_emitter:
            # Generate environment ID and name
            if environment_type is None:
                env_type = "network" if self.is_network_environment() else "execution"
                env_subtype = getattr(self, "env_sub_type", "")
                environment_type = f"{env_type}_{env_subtype}".rstrip("_")
            if environment_name is None:
                environment_name = getattr(self, "env_name", self.__class__.__name__)
            if environment_id is None:
                environment_id = f"{environment_type}_{environment_name}"

            # Store details in environment object for reference if needed
            if hasattr(self, "initialization_details"):
                self.initialization_details.update(details or {})
            else:
                self.initialization_details = details or {}

            self.event_emitter.emit_environment_initialization_completed(
                environment_id=environment_id,
                environment_name=environment_name,
                environment_type=environment_type,
                duration_seconds=duration_seconds,
                initialization_details=details,
            )

    def notify_environment_setup_completed(
        self, success: bool, details: Dict[str, Any] = None
    ):
        """Notify that environment setup has completed using the event emitter.

        Args:
            success: Whether the setup was successful
            details: Additional details about the setup. Those of a failed one
                give the error's text as ``error_message``, or else as
                ``error``, and its kind as ``error_type``
        """
        if hasattr(self, "event_emitter") and self.event_emitter:
            # Generate environment ID and name
            env_type = getattr(self, "env_type", "unknown")
            env_subtype = getattr(self, "env_sub_type", "")
            environment_type = f"{env_type}_{env_subtype}".rstrip("_")
            environment_name = getattr(self, "env_name", self.__class__.__name__)
            environment_id = f"{environment_type}_{environment_name}"

            # First ensure environment is created
            if not hasattr(self, "_environment_created"):
                self.event_emitter.emit_environment_created(
                    environment_id=environment_id,
                    environment_name=environment_name,
                    environment_type=environment_type,
                    # A failed set-up's details are its error, no configuration
                    environment_config=details if success else None,
                )
                self._environment_created = True

            # Emit the appropriate event based on success
            if success:
                self.event_emitter.emit_environment_setup_completed(
                    environment_id=environment_id,
                    environment_name=environment_name,
                    environment_type=environment_type,
                    duration_seconds=details.get("duration") if details else None,
                    setup_details=details,
                )
            else:
                error_message = _error_told(details)
                self.event_emitter.emit_environment_setup_failed(
                    environment_id=environment_id,
                    environment_name=environment_name,
                    environment_type=environment_type,
                    error_message=(
                        "Environment setup failed"
                        if error_message is None
                        else error_message
                    ),
                    error_type=(details or {}).get("error_type"),
                )
                self.setup_failure_sent = error_message

    def notify_environment_teardown(
        self, success: bool, details: Dict[str, Any] = None
    ):
        """Notify that environment teardown has completed using the event emitter.

        Args:
            success: Whether the teardown was successful
            details: Additional details about the teardown. Those of a failed
                one give the error's text as ``error_message``, or else as
                ``error``, its kind as ``error_type``, and as
                ``partial_cleanup`` whether the services stopped without an
                error being kept
        """
        if hasattr(self, "event_emitter") and self.event_emitter:
            # Generate environment ID and name
            env_type = getattr(self, "env_type", "unknown")
            env_subtype = getattr(self, "env_sub_type", "")
            environment_type = f"{env_type}_{env_subtype}".rstrip("_")
            environment_name = getattr(self, "env_name", self.__class__.__name__)
            environment_id = f"{environment_type}_{environment_name}"

            # Emit the appropriate event based on success
            if success:
                self.event_emitter.emit_environment_teardown_completed(
                    environment_id=environment_id,
                    environment_name=environment_name,
                    environment_type=environment_type,
                    duration_seconds=details.get("duration") if details else None,
                    cleanup_details=details,
                )
            else:
                error_message = _error_told(details)
                self.event_emitter.emit_environment_teardown_failed(
                    environment_id=environment_id,
                    environment_name=environment_name,
                    environment_type=environment_type,
                    error_message=(
                        "Environment teardown failed"
                        if error_message is None
                        else error_message
                    ),
                    error_type=(details or {}).get("error_type"),
                    partial_cleanup=(details or {}).get("partial_cleanup"),
                )

    def notify_experiment_early_finish(
        self, reason: str, details: Dict[str, Any] = None
    ):
        """Notify that the experiment should finish early using the event emitter.

        Args:
            reason: Why the experiment should finish early
            details: Additional details about the early finish
        """
        if hasattr(self, "event_emitter") and self.event_emitter:
            # Generate environment ID and name for error tracking
            env_type = getattr(self, "env_type", "unknown")
            env_subtype = getattr(self, "env_sub_type", "")
            environment_type = f"{env_type}_{env_subtype}".rstrip("_")
            environment_name = getattr(self, "env_name", self.__class__.__name__)
            environment_id = f"{environment_type}_{environment_name}"

            # Since EnvironmentEventEmitter doesn't have emit_experiment_finished_early,
            # we emit an environment error event instead
            self.event_emitter.emit_environment_error(
                environment_id=environment_id,
                environment_name=environment_name,
                environment_type=environment_type,
                error_message=f"Experiment finished early: {reason}",
                error_type="early_termination",
                error_details=details,
            )

    def notify_environment_event(
        self, event_name: str, details: Optional[Dict[str, Any]] = None
    ):
        """Notify of a generic environment event.

        Args:
            event_name: The name of the event
            details: Additional details about the event. Those of
                ``environment_teardown_started`` give why it began as ``reason``
        """
        if hasattr(self, "event_emitter") and self.event_emitter:
            # Generate environment ID and name
            env_type = getattr(self, "env_type", "unknown")
            env_subtype = getattr(self, "env_sub_type", "")
            environment_type = f"{env_type}_{env_subtype}".rstrip("_")
            environment_name = getattr(self, "env_name", self.__class__.__name__)
            environment_id = f"{environment_type}_{environment_name}"

            # Use the appropriate EnvironmentEventEmitter method based on event_name
            if event_name == "services_deployment_started":
                self.event_emitter.emit_environment_resource(
                    environment_id=environment_id,
                    environment_name=environment_name,
                    environment_type=environment_type,
                    resource_type="services",
                    resource_action="deployment_started",
                    resource_details=details,
                )
            elif event_name == "services_deployment_completed":
                success = details.get("success", True) if details else True
                if success:
                    self.event_emitter.emit_environment_resource(
                        environment_id=environment_id,
                        environment_name=environment_name,
                        environment_type=environment_type,
                        resource_type="services",
                        resource_action="deployment_completed",
                        resource_details=details,
                    )
                else:
                    self.event_emitter.emit_environment_error(
                        environment_id=environment_id,
                        environment_name=environment_name,
                        environment_type=environment_type,
                        error_message=(
                            details.get("error_message", "Service deployment failed")
                            if details
                            else "Service deployment failed"
                        ),
                        error_type="deployment_error",
                        error_details=details,
                    )
            elif event_name == "environment_teardown_started":
                self.event_emitter.emit_environment_teardown_started(
                    environment_id=environment_id,
                    # The run's log names the environment by its class here, as
                    # it does when the environment is destroyed
                    environment_name=self.__class__.__name__,
                    environment_type=environment_type,
                    reason=(details or {}).get("reason"),
                )
            else:
                # For other events, emit as environment resource event
                self.event_emitter.emit_environment_resource(
                    environment_id=environment_id,
                    environment_name=environment_name,
                    environment_type=environment_type,
                    resource_type="generic",
                    resource_action=event_name,
                    resource_details=details,
                )

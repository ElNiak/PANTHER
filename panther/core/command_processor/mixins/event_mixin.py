"""Command Event Mixin.

Provides ``CommandEventMixin`` for emitting command-generation and Docker-build
lifecycle events through the PANTHER service emitter. It is mixed into the
service-manager interface ``IServiceManager``, the service-manager mixin
``ServiceManagerDockerMixin`` and the environment-side mixin ``StagedDockerMixin``.
Each method emits only when the host has a truthy ``self.service_emitter``, and
otherwise does nothing. When it emits:

- every method reads ``self.service_name``, falling back to the host's class name;
- the two command-generation methods and ``emit_docker_build_started`` read
  ``self.implementation_name``, falling back to ``"unknown"``; the build-started
  event also uses it as the image name when no ``image_name`` is passed;
- the two command-generation methods send the name of the host's protocol:
  ``self.service_protocol.name`` when the host has a ``service_protocol`` with a
  non-empty ``name``, otherwise ``self.protocol.name`` when it has a ``protocol``
  with one, otherwise ``"unknown"`` (a plain string such as ``"quic"`` has no
  ``name`` attribute, and a name of None or ``""`` is empty, so both fall
  through);
- ``emit_command_generated`` sends the whole command when a command audit is
  registered with the emitter's event manager, and otherwise the command cut at
  200 characters, with the name the host's ``get_test_context()`` returns, or
  None when the host has no such method, under the entity id
  ``<service>:<phase>:<kind>:<test>``, or ``<service>:<phase>:<kind>`` when the
  test name is None or empty;
- after emitting, every method logs through ``self.logger``: a host with a truthy
  emitter must provide it, or the call raises ``AttributeError`` once the event has
  gone out, while a host without a truthy emitter needs no logger.

Events emitted:
    - ``command_generation_started`` / ``command_generated`` per build phase.
    - ``docker_build_started`` / ``docker_build_completed`` (or failed).
"""

import logging
import sys
from typing import Callable, Optional

from panther.core.command_processor.utils.summarizer import CommandSummarizer


def _protocol_name_of(host: object) -> Optional[str]:
    """Return the name of the protocol a mixin host runs.

    ``service_protocol`` is read first, then ``protocol``: the first of the two
    whose ``name`` is truthy gives it. A protocol that is absent, None, has no
    ``name`` attribute, or has a name of None or ``""`` falls through.

    Args:
        host: The object the mixin is mixed into.

    Returns:
        The protocol's name, or ``"unknown"`` when neither attribute has one.
    """
    for attribute in ("service_protocol", "protocol"):
        name = getattr(getattr(host, attribute, None), "name", None)
        if name:
            return name
    return "unknown"


class CommandEventMixin:
    """Emit command-generation and Docker-build lifecycle events.

    Used by service managers and by ``StagedDockerMixin``; see the module docstring.
    """

    def emit_command_generation_started(self, phase: str) -> None:
        """Emit an event when command generation starts for a specific phase.

        Args:
            phase: The command generation phase (pre_compile, compile, post_compile, run, post_run)
        """
        if hasattr(self, "service_emitter") and self.service_emitter:
            service_name = getattr(self, "service_name", self.__class__.__name__)
            self.service_emitter.emit_command_generation_started(
                service_id=service_name,
                service_name=service_name,
                phase=phase,
                implementation=getattr(self, "implementation_name", "unknown"),
                protocol=_protocol_name_of(self),
            )
            self.logger.debug(
                f"Emitted command generation started event for phase: {phase}"
            )

    def emit_command_generated(
        self,
        phase: str,
        command: str,
        command_type: Optional[str] = None,
        log_text: Optional[Callable[[], str]] = None,
    ) -> None:
        """Emit an event when a command has been generated.

        The event carries the whole command when a command audit is registered
        with the emitter's event manager, and otherwise the command cut at 200
        characters. The DEBUG line always logs the text of ``log_text``, or the
        command when none is given, cut at 200 characters and masked by
        ``CommandSummarizer``; the event's command is not masked. The event also
        carries the name of the test the host runs in when the host has a
        ``get_test_context`` method (None otherwise). Its entity id is
        ``<service>:<phase>:<kind>:<test>``, the kind being ``command_type`` or
        ``"generated"``, and ends at the kind when the test name is None or
        empty. The event manager drops an event only when its type, entity id
        and data all repeat an earlier one's. The data hold the test, the phase
        and the kind too, so each is delivered whether or not it has its own id.

        Args:
            phase: The command generation phase
            command: The generated command (or command description)
            command_type: The kind of command, such as ``"final"`` for the
                commands a service's entrypoint receives; None for a command
                as the service generated it
            log_text: Returns the text the DEBUG line logs in place of the
                command, such as one made from commands whose environment is
                already masked; called only when that line is logged. None to
                log the command
        """
        if hasattr(self, "service_emitter") and self.service_emitter:
            service_name = getattr(self, "service_name", self.__class__.__name__)
            test_name = getattr(self, "get_test_context", lambda: None)()
            entity_id = f"{service_name}:{phase}:{command_type or 'generated'}"
            if test_name:
                entity_id = f"{entity_id}:{test_name}"

            # Truncate command if too long for logging
            command_preview = command[:200] + "..." if len(command) > 200 else command
            # Only the command audit needs the whole command
            from panther.core.observer.impl.command_audit_observer import (
                CommandAuditObserver,
            )

            event_manager = getattr(self.service_emitter, "event_manager", None)
            audit_on = (
                event_manager is not None
                and event_manager.get_observer_by_type(CommandAuditObserver) is not None
            )

            self.service_emitter.emit_command_generated(
                service_id=entity_id,
                service_name=service_name,
                phase=phase,
                command=command if audit_on else command_preview,
                implementation=getattr(self, "implementation_name", "unknown"),
                protocol=_protocol_name_of(self),
                command_type=command_type,
                test_name=test_name,
            )
            if self.logger.isEnabledFor(logging.DEBUG):
                shown = command if log_text is None else log_text()
                shown_preview = shown[:200] + "..." if len(shown) > 200 else shown
                masked_preview = CommandSummarizer.summarize_single_command(
                    str(shown_preview), sys.maxsize
                )
                self.logger.debug(
                    f"Emitted command generated event for phase {phase}: "
                    f"{masked_preview}"
                )

    def emit_docker_build_started(
        self, dockerfile_path: str, image_name: str = None
    ) -> None:
        """Emit an event when Docker image build starts.

        Args:
            dockerfile_path: Path to the Dockerfile being built
            image_name: Name of the image being built (optional)
        """
        if hasattr(self, "service_emitter") and self.service_emitter:
            service_name = getattr(self, "service_name", self.__class__.__name__)
            # Use provided image_name or try to infer from implementation_name
            if image_name is None:
                image_name = getattr(self, "implementation_name", "unknown")

            self.service_emitter.emit_docker_build_started(
                service_id=service_name,
                service_name=service_name,
                dockerfile_path=dockerfile_path,
                implementation=getattr(self, "implementation_name", "unknown"),
                image_name=image_name,
            )
            self.logger.info(
                f"Emitted Docker build started event for: {dockerfile_path}"
            )

    def emit_docker_build_completed(
        self, image_name: str, success: bool, error_message: str = None
    ) -> None:
        """Emit an event when Docker image build completes.

        Args:
            image_name: Name of the Docker image that was built
            success: Whether the build was successful
            error_message: Optional error message if build failed
        """
        if hasattr(self, "service_emitter") and self.service_emitter:
            service_name = getattr(self, "service_name", self.__class__.__name__)

            if success:
                self.service_emitter.emit_docker_build_completed(
                    service_id=service_name,
                    service_name=service_name,
                    image_name=image_name,
                    success=True,
                    build_duration=0,  # Duration would need to be tracked separately
                )
                self.logger.info(
                    f"Emitted Docker build completed event for image: {image_name}"
                )
            else:
                # For failed builds, use emit_docker_build_failed which accepts error_message
                if hasattr(self.service_emitter, "emit_docker_build_failed"):
                    self.service_emitter.emit_docker_build_failed(
                        service_id=service_name,
                        service_name=service_name,
                        error_message=error_message or "Docker build failed",
                        dockerfile_path="",  # Would need to be passed in
                        build_duration=0,
                    )
                else:
                    # Fallback: just emit completed with success=False
                    self.service_emitter.emit_docker_build_completed(
                        service_id=service_name,
                        service_name=service_name,
                        image_name=image_name,
                        success=False,
                        build_duration=0,
                    )
                self.logger.error(
                    f"Emitted Docker build failed event for image: {image_name}"
                )

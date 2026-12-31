"""Command processing mixins.

Cross-cutting concerns composed into their hosts via multiple inheritance:

- ``CommandEventMixin``        -- emits command-generation and Docker-build
  events through the service emitter. It is mixed into the service-manager
  interface ``IServiceManager``, the service-manager mixin
  ``ServiceManagerDockerMixin`` and ``StagedDockerMixin``, the Docker mixin
  of the localhost single-container and Shadow NS network environments.
- ``CommandModificationMixin`` -- applies pre/post-run command modifications
  and environment-variable injection with event emission and state tracking.
  It is mixed into ``BaseExecutionEnvironment``, the base class of every
  execution environment.
"""

from panther.core.command_processor.mixins.event_mixin import CommandEventMixin
from panther.core.command_processor.mixins.modification_mixin import (
    CommandModificationMixin,
)

__all__ = [
    "CommandModificationMixin",
    "CommandEventMixin",
]

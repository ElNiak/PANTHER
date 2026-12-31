"""Localhost single-container network environment configuration schema."""

from typing import ClassVar, Dict

from pydantic import Field

from panther.config.core.models.environment import NetworkEnvironmentConfig


class LocalhostSingleContainerConfig(NetworkEnvironmentConfig):
    """Localhost single-container network environment configuration.

    Lightweight testing environment where all services run in a single
    Docker container on localhost. Ideal for simple protocol testing with
    minimal network complexity, offering quick setup for development and
    initial verification before moving to multi-container environments.

    Services communicate directly via localhost networking within a
    single container. Uses ``EnvironmentManagerDockerMixin`` for
    consistent Docker operations.

    The container has a network of its own: a service and a program on the
    computer do not reach each other through 127.0.0.1, and a service's
    ``ports`` are not published.

    Inherited from NetworkEnvironmentConfig:
        enabled (bool): Must stay true: false is refused at load. Default: True.

    Example YAML::

        network_environment:
          type: localhost_single_container
          environment:
            DEBUG: "1"
    """

    # The run.sh this environment renders applies no execution environment.
    applies_execution_environments: ClassVar[bool] = False

    type: str = Field(
        default="localhost_single_container", description="Network environment type"
    )
    version: str = Field(default="3.8", description="Docker version compatibility")
    environment: Dict[str, str] = Field(
        default_factory=dict, description="Environment variables"
    )

"""Docker Builder Module - Container Build System for PANTHER.

Singleton Docker management system providing image building, container
lifecycle management, and cross-platform support for protocol testing
environments.

Architecture::

    DockerBuilder (singleton)
        │
        └── Plugin Integration       ── per-plugin Dockerfile generation
            │
            ├── caching/             ── local image list and image registry
            ├── plugin_mixin/        ── plugin-specific Docker integration
            └── utils/               ── Docker client utilities

Key Capabilities:
    - **Singleton Pattern**: single Docker client instance per application
    - **Image Reuse**: an image there under its name is used as it is; for a
      build, Docker's own build cache decides what runs again
    - **Cross-Platform**: resilient fallback mechanisms for ARM/x86 builds
    - **Plugin Integration**: each plugin contributes Dockerfile fragments
      via mixin-based architecture

Example::

    from panther.core.docker_builder import DockerBuilder

    builder = DockerBuilder.get_instance()
    builder.build_image(tag="panther/picoquic:latest", path="./docker")

See Also:
    `panther.core.command_processor` -- command generation for containers
    `panther.plugins.environments` -- environment deployment using Docker
"""

from .docker_builder import DockerBuilder

__all__ = [
    "DockerBuilder",
]

"""Execution environment plugins for runtime monitoring and profiling.

Execution environments wrap service processes with monitoring, profiling,
and analysis tools. They modify Docker commands (via ``LD_PRELOAD``,
command prefixes, or environment variables) to inject instrumentation
without changing the service itself.

Available Plugins:
    - **gdb** -- automated crash analysis, stack traces, core dumps
    - **gperf_cpu** -- CPU profiling via Google Performance Tools
    - **gperf_heap** -- heap allocation profiling via Google Performance Tools
    - **strace** -- system-call tracing
    - **memcheck** -- Valgrind memory error detection
    - **helgrind** -- Valgrind thread-safety analysis
    - **iterations** -- runs a service's command several times in its container

All plugins inherit from ``BaseExecutionEnvironment`` and implement
``IExecutionEnvironment``. Configuration uses Pydantic schemas in
each plugin's ``config_schema.py``.

Creating a New Execution Environment Plugin:
    Directory structure::

        plugins/environments/execution_environment/your_plugin/
        +-- __init__.py
        +-- your_plugin.py      # Inherits from BaseExecutionEnvironment
        +-- config_schema.py    # Pydantic config passed as env_config_to_test

    Key methods to implement:
        - ``setup_environment()`` -- install/configure the tool in the container
        - ``is_service_compatible()`` -- return False for a selected service
          the tool cannot wrap; ``setup_environment`` calls it on each selected
          service and sets up only the ones it accepts (``gdb``,
          ``gperf_cpu`` and ``gperf_heap`` override it)
        - ``generate_command()`` -- wrap the service command with instrumentation

    The services an environment sets up are selected before its own setup: a
    ``services`` list in its config names them; without one, testers are left
    out unless the class sets ``wraps_testers_by_default`` (``iterations``
    does).

    Subclasses access configuration directly via ``self.env_config_to_test``
    (the typed config object). The convenience helper ``_get_config_value()``
    delegates to ``getattr(self.env_config_to_test, field_name, default)``.

    Reference implementations: ``gperf_cpu/``, ``strace/``, ``memcheck/``.
"""

from .base_execution_environment import BaseExecutionEnvironment
from .execution_environment_interface import IExecutionEnvironment

__all__ = ["BaseExecutionEnvironment", "IExecutionEnvironment"]

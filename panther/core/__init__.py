"""PANTHER Core Framework.

Central orchestration engine for network protocol testing, implementing
experiment lifecycle management through event-driven architecture and
plugin-based extensibility.

Architecture::

    ┌─────────────────┐    ┌──────────────┐    ┌─────────────┐
    │ Experiment      │───>│ Event        │───>│ Observers   │
    │ Manager         │    │ System       │    │             │
    └─────────────────┘    └──────────────┘    └─────────────┘
             │                       │                 │
             v                       v                 v
    ┌─────────────────┐    ┌──────────────┐    ┌─────────────┐
    │ Command         │    │ Test Cases   │    │ Metrics     │
    │ Processor       │    │              │    │ System      │
    └─────────────────┘    └──────────────┘    └─────────────┘
             │                       │                 │
             v                       v                 v
    ┌─────────────────┐    ┌──────────────┐    ┌─────────────┐
    │ Plugin          │    │ Docker       │    │ Results     │
    │ Manager         │    │ Builder      │    │ Manager     │
    └─────────────────┘    └──────────────┘    └─────────────┘

Primary Components:

    ExperimentManager
        Central facade orchestrating experiment lifecycle. Uses
        event-driven coordination (EventManager + EmitterRegistry),
        observer pattern for pluggable monitoring, and facade
        pattern delegating to PluginManager.

    TestCase
        Mixin-composed test execution engine with five specialized
        mixins, state machine transitions (PENDING -> RUNNING ->
        COLLECTING -> DONE/ERROR), Docker orchestration, and
        performance metrics collection.

    Plugin System
        Singleton PluginManager with thread-safe initialization,
        multi-level caching with TTL, protocol/service/environment
        plugin types, and Docker integration.

Design Patterns:
    - Event-Driven Architecture: central event bus for subsystem communication
    - Observer Pattern: pluggable observers for metrics, logging, analysis
    - Facade Pattern: ExperimentManager as unified interface
    - Mixin Composition: modular capabilities through multiple inheritance

Module Organization::

    core/
    ├── experiment_manager.py      # Central orchestration
    ├── experiment_observer.py     # Observer setup of the ExperimentManager
    ├── experiment_analysis.py     # Log statistics and the experiment report
    ├── events/                    # Typed event system
    ├── observer/                  # Observer pattern implementation
    ├── command_processor/         # Structured command generation
    ├── template/                  # Jinja2 template rendering
    ├── docker_builder/            # Container build system
    ├── test_cases/                # Mixin-based test execution
    ├── metrics/                   # Performance monitoring
    ├── outputs/                   # Output collection and aggregation
    ├── reporting/                 # Report generation
    ├── exceptions/                # Framework-specific errors
    └── utils/                     # Supporting utilities

Example::

    from panther.config.core.manager import ConfigurationManager
    from panther.core.experiment_manager import ExperimentManager

    config_manager = ConfigurationManager()
    global_config, experiment_config = config_manager.load_full_config("config.yaml")
    with ExperimentManager(global_config=global_config) as experiment:
        experiment.initialize_experiments(experiment_config)
        experiment.run_tests()
"""

# Define the public API - but use lazy imports to avoid circular dependencies
__all__ = [
    "experiment_manager",
    "observer",
    "test_cases",
    "utils",
    "exceptions",
]


def __getattr__(name):  # pylint: disable=invalid-name
    """Load a public submodule on first access, to avoid circular imports.

    Args:
        name: The attribute looked up on ``panther.core``.

    Returns:
        The submodule ``panther.core.<name>`` for a name in ``__all__``.

    Raises:
        AttributeError: For any other name.
        ImportError: When the submodule named in ``__all__``, or a module it
            imports, fails to import. ``hasattr`` does not catch it. Any
            other exception such an import raises reaches the caller as it
            is; an AttributeError then makes ``hasattr`` return False.
    """
    if name in __all__:
        import importlib  # pylint: disable=import-outside-toplevel

        # import_module, not ``from . import``: a from-import first asks this
        # package for the name, which calls this function again.
        return importlib.import_module(f"{__name__}.{name}")
    else:
        raise AttributeError(f"module '{__name__}' has no attribute '{name}'")

"""Feature Registry for dynamic feature logging registration.

This module provides a centralized registry where plugins and modules
can register themselves for feature-specific logging.
"""

import logging
from threading import Lock
from typing import Dict, List, Optional, Set, Tuple, Union


class FeatureRegistry:
    """Centralized registry for feature-to-module mappings.

    Allows plugins and modules to dynamically register themselves
    for specific feature categories, enabling automatic feature
    detection and logging configuration.
    """

    _instance = None
    # On the class too: __new__ publishes the instance before it gives it a flag
    # of its own, and another thread may read the flag in between
    _initialized = False
    _lock = Lock()

    def __new__(cls):
        """Return the one registry instance, creating it on the first call."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        """Set up the empty mappings once; later calls change nothing.

        Once the registry is set up, a call takes no lock, so asking for it
        never waits for a registration in progress, even one on the same
        thread. The set-up runs under the lock, which ``__new__`` has let go
        of, and checks again there: a second construction on another thread
        waits for the first set-up to end, and cannot replace tables that
        already hold features. The flag is set last, so a call that finds it
        set finds every table.
        """
        if self._initialized:
            return
        # Fetched before the lock is taken: getLogger takes logging's own lock
        logger = logging.getLogger(__name__)
        with self._lock:
            if not self._initialized:
                self._feature_mappings: Dict[str, Set[str]] = {}
                self._module_features: Dict[str, str] = {}
                self._pattern_mappings: Dict[str, Set[str]] = {}
                self._fallback_patterns: Dict[str, Set[str]] = {}
                # The primary and the fallback patterns as detect_feature walks
                # them, rebuilt under the lock whenever a pattern table changes
                self._pattern_tables: Tuple[
                    Tuple[Tuple[str, Tuple[str, ...]], ...], ...
                ] = ((), ())
                self._logger = logger
                self._initialized = True

    def register_feature(
        self,
        feature: str,
        module_patterns: Union[str, List[str]],
        module_name: Optional[str] = None,
        fallback: bool = False,
    ) -> None:
        """Register module patterns for a specific feature.

        Args:
            feature: Feature name (e.g., 'docker_operations', 'command_generation')
            module_patterns: String pattern or list of patterns to match module names
            module_name: Optional specific module name for direct mapping
            fallback: Register the patterns as fallback patterns, which
                ``detect_feature`` tries only after every feature's primary
                patterns have failed, in registration order. Applies only to
                module_patterns; a module_name is always a direct mapping,
                which outranks every pattern. A direct mapping matches only a
                name equal to the whole module_name, compared
                case-insensitively; a name that extends it, such as a
                submodule or child logger, falls through to the patterns.
        """
        # The patterns as given, for the log line: a generator gives them only once
        given_patterns: List[str] = []
        with self._lock:
            try:
                # Ensure feature exists in mappings
                if feature not in self._feature_mappings:
                    self._feature_mappings[feature] = set()
                patterns_by_feature = (
                    self._fallback_patterns if fallback else self._pattern_mappings
                )
                if feature not in patterns_by_feature:
                    patterns_by_feature[feature] = set()

                # Handle module patterns
                if isinstance(module_patterns, str):
                    module_patterns = [module_patterns]

                for pattern in module_patterns:
                    patterns_by_feature[feature].add(pattern.lower())
                    self._feature_mappings[feature].add(pattern.lower())
                    given_patterns.append(pattern)

                # Handle direct module name mapping
                if module_name:
                    self._module_features[module_name.lower()] = feature
                    self._feature_mappings[feature].add(module_name.lower())
            finally:
                # Also when the registration raises: detect_feature then matches
                # the patterns added before the error, as the tables hold them
                self._copy_pattern_tables()

        # Logged once the lock is free: a handler on this thread may call
        # features() or register, which take it
        self._logger.debug(
            f"Registered feature '{feature}' with patterns: {given_patterns}"
        )

    def register_module(self, module_name: str, feature: str) -> None:
        """Register a specific module for a feature.

        Args:
            module_name: Full module name (e.g., 'panther.plugins.services.picoquic')
            feature: Feature name
        """
        with self._lock:
            # Lowered first, and mapped last: a name that cannot be lowered or
            # hashed changes neither table, and a feature that cannot be listed
            # gets no mapping
            module_lower = module_name.lower()

            # The name joins the feature's names before a new feature is listed
            names = self._feature_mappings.get(feature, set())
            names.add(module_lower)
            self._feature_mappings[feature] = names
            self._module_features[module_lower] = feature

        # Logged once the lock is free: a handler on this thread may call
        # features() or register, which take it
        self._logger.debug(f"Registered module '{module_name}' for feature '{feature}'")

    def detect_feature(self, module_name: str) -> Optional[str]:
        """Detect the feature for a given module name.

        A direct module mapping wins. Otherwise the first feature, in
        registration order, with a primary pattern found in the name is
        returned, and only when no primary pattern matches are the fallback
        patterns tried, in the same way.

        The lookup takes no lock. The direct mappings are read with one
        dictionary lookup, never a membership test and then an index, which a
        reset on another thread could split. The patterns are matched against a
        copy of the pattern tables, which every registration of patterns, and a
        reset, builds under the lock and replaces whole, read once here, so a
        registration on another thread during the lookup changes nothing the
        lookup walks, and the lookup never waits for a registration in progress.
        The order of the two reads counts, the direct mappings first and the
        copy after them: a reset drops the direct mappings last, so a lookup
        that no longer finds its name there finds no old pattern either.

        A lookup runs on every record the log statistics count, and their
        collector and handler call it while they hold their own locks. A lock
        here would be taken after theirs, so a Ctrl-C handler that reads the
        statistics or logs in the middle of a lookup could wait for a thread
        that is waiting for this lookup, and hang the run.

        Args:
            module_name: Module name to analyze

        Returns:
            Detected feature name or None
        """
        module_lower = module_name.lower()

        # Check direct module mapping first
        feature = self._module_features.get(module_lower)
        if feature is not None:
            return feature

        # The copy of the pattern tables, primary before fallback
        pattern_tables = self._pattern_tables

        # Check pattern matching
        for patterns_by_feature in pattern_tables:
            for feature, patterns in patterns_by_feature:
                for pattern in patterns:
                    if pattern in module_lower:
                        return feature

        return None

    def _copy_pattern_tables(self) -> None:
        """Rebuild the copy of the pattern tables detect_feature walks.

        Called with the lock held, after a pattern table changes; the copy
        replaces the last one whole, so a lookup that already holds the last
        one walks it unchanged.
        """
        self._pattern_tables = tuple(
            tuple((feature, tuple(patterns)) for feature, patterns in table.items())
            for table in (self._pattern_mappings, self._fallback_patterns)
        )

    def features(self) -> Tuple[str, ...]:
        """Return the registered features, in the order they were first registered.

        A feature registered again, with more patterns or as a fallback, keeps
        its first place.

        Returns:
            The feature names, each once.
        """
        with self._lock:
            return tuple(self._feature_mappings)

    def reset(self) -> None:
        """Reset the entire registry.

        One lookup on another thread meanwhile gives its answer from before the
        reset, or None. That holds for each lookup by itself: a caller that asks
        for several names, as the log statistics do, may get one answer from
        before the reset and one from after it.
        """
        with self._lock:
            self._feature_mappings.clear()
            self._pattern_mappings.clear()
            self._fallback_patterns.clear()
            self._copy_pattern_tables()
            # Last: detect_feature reads the direct mappings first, without the
            # lock, so a name that has lost its mapping finds no old pattern
            self._module_features.clear()


# Global registry instance
feature_registry = FeatureRegistry()


def register_feature(
    feature: str,
    module_patterns: Union[str, List[str]],
    module_name: Optional[str] = None,
    fallback: bool = False,
) -> None:
    """Convenience function to register a feature.

    Args:
        feature: Feature name
        module_patterns: Pattern(s) to match module names
        module_name: Optional specific module name
        fallback: Register the patterns as fallback patterns, tried only
            after every feature's primary patterns have failed, in
            registration order. Applies only to module_patterns; a
            module_name is always a direct mapping, which outranks every
            pattern. A direct mapping matches only a name equal to the whole
            module_name, compared case-insensitively; a name that extends it,
            such as a submodule or child logger, falls through to the
            patterns.
    """
    feature_registry.register_feature(feature, module_patterns, module_name, fallback)


def register_module_feature(module_name: str, feature: str) -> None:
    """Convenience function to register a module for a feature.

    Args:
        module_name: Module name
        feature: Feature name
    """
    feature_registry.register_module(module_name, feature)


# Decorator for automatic registration
def feature_logger(feature: str, patterns: Optional[Union[str, List[str]]] = None):
    """Decorator to automatically register a class/module for a feature.

    The class's module and the class's full name, ``<module>.<class>``, are
    mapped to the feature directly. The full name is the one
    ``FeatureLoggerMixin`` gives a class's logger. The full name is compared
    without case and replaces a mapping the registry already holds under it,
    such as that of a submodule with the class's name in lower case. The class's
    bare name is not registered: a logger with only that name, or with a name
    that extends the full one, needs a pattern in ``patterns``. When several
    classes of one module are decorated, the module's own name keeps the feature
    of the last one.

    Args:
        feature: Feature name to register for
        patterns: Optional additional patterns to register

    Usage:
        @feature_logger('docker_operations', ['docker', 'container'])
        class DockerBuilder:
            pass
    """

    def decorator(cls):
        # Register the class module
        module_name = cls.__module__
        register_module_feature(module_name, feature)

        # Register additional patterns if provided
        if patterns:
            register_feature(feature, patterns, module_name)

        # Also map the class's full name. As a pattern, the bare name would
        # match every logger whose name holds that word
        register_module_feature(f"{module_name}.{cls.__name__}", feature)

        return cls

    return decorator


# Initialize with some core patterns
def _initialize_core_patterns():
    """Initialize the registry with core PANTHER patterns.

    ``detect_feature`` returns the first feature, in registration order, with a
    pattern found in the name, so a feature whose names also hold a more
    general feature's pattern is registered before that feature.
    """
    # Core Components
    register_feature("command_generation", ["command", "cmd", "processor"])
    register_feature("template_rendering", ["template", "render", "jinja"])
    # The Compose port manager, before docker_compose's "compose". With "compose"
    # in the patterns: "portmanager" alone is also in ReportManager, ExportManager,
    # TransportManager and the like
    register_feature("port_management", ["compose_port_manager", "composeportmanager"])
    # The Docker environments, before docker_operations' "docker"
    register_feature("docker_compose", ["docker_compose", "compose"])
    register_feature("localhost_container", ["localhost"])
    register_feature("docker_operations", ["docker", "container"])
    register_feature("config_processing", ["config", "configuration", "schema"])
    # The storage observer, before event_system's "observer"
    register_feature(
        "data_storage", ["storage_observer", "storageobserver", "database"]
    )
    register_feature("event_system", ["event", "emitter", "state", "observer"])
    # The output aggregator, before file_operations' "output"
    register_feature("output_aggregation", ["aggregator"])
    register_feature("file_operations", ["file", "output", "storage", "utils"])

    # Service Management
    # The Ivy tester, before service_managers' "service"
    register_feature("ivy_operations", ["ivy", "panther_ivy"])
    register_feature("service_managers", ["service", "manager", "factory"])
    register_feature(
        "quic_services",
        ["quic", "picoquic", "aioquic", "lsquic", "mvfst", "quiche", "quinn"],
    )

    # Environment and protocol plugins, before plugin_loading's "plugin"
    register_feature("shadow_ns", ["shadow"])
    register_feature(
        "execution_environment",
        [
            "execution_environment",
            "exec_env",
            "strace",
            "gperf",
            "memcheck",
            "helgrind",
        ],
    )
    register_feature("network_environments", ["network_environment", "net_env"])
    register_feature("protocol_communication", ["protocol", "communication"])
    register_feature("plugin_loading", ["plugin", "loader", "discovery", "catalog"])

    # Protocol Operations
    register_feature("certificate_management", ["cert", "certificate", "tls", "ssl"])
    register_feature("network_setup", ["network", "networking"])

    # Data and Metrics
    register_feature(
        "metrics_collection", ["metrics", "monitor", "collector", "reporter"]
    )
    register_feature("result_processing", ["result", "processor"])

    # Development and Debugging
    register_feature("test_execution", ["test", "experiment"])
    register_feature("validation_checks", ["validation", "validator"])
    register_feature("error_handling", ["error", "exception", "fail"])

    # Fallback patterns: tried only when no pattern above matches, so a name
    # such as "TestCase.HTTP GET test" keeps the feature its other words give it
    register_feature("protocol_communication", ["http"], fallback=True)
    # The workflow tracker's own logger is also mapped directly: its name holds
    # event_system's "observer" and "state", which a fallback never outranks
    register_feature(
        "experiment_workflow",
        ["workflow_tracker"],
        module_name="panther.core.observer.workflow.workflow_tracker."
        "WorkflowStateTracker",
        fallback=True,
    )


# Initialize core patterns on module import
_initialize_core_patterns()

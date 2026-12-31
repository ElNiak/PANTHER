"""PANTHER's test suite keeps its structure, apart from the exceptions listed here.

Eight rules hold over the Python files git tracks under ``tests/`` and over the
pytest configuration files git tracks anywhere in the repository:

1. No ``assert True``: it proves nothing, whether it is a test's only assertion,
   the last line of a real test or an arm of an ``except``.
2. No ``try``/``except ImportError`` (or ``ModuleNotFoundError``) around an import
   of ``panther`` or of the ``panther_ivy`` submodule whose handler goes on (it
   neither raises nor calls ``fail``), and no ``pytest.importorskip`` of either:
   an in-repo import that fails must fail the test. The one shared check that
   skips when the submodule is absent will be the exception.
3. The root ``pytest.ini`` sets ``xfail_strict = true``, and no xfail says
   ``strict=False``.
4. No test reaches a private name of an in-repo module (``panther``, or
   ``panther_ivy`` on the ``pythonpath``): a ``_name`` imported from it, read
   through a name imported from it (``module._x``, ``Class._x``), named in a
   ``patch(...)`` string, or named as the attribute of a ``patch.object``,
   ``setattr``, ``delattr``, ``getattr`` or ``hasattr`` call on such a name.
   Attributes of instances are not read. The shared fixtures that snapshot and
   restore ``LoggerFactory`` and the observer factory will be the only
   permanent entries.
5. No file under ``tests/`` imports a conftest, a test file or any other module
   of ``tests/``: helpers come from the helper package, named in
   ``HELPER_PACKAGE`` once it exists.
6. Exactly one pytest configuration, the root ``pytest.ini``: no other
   ``pytest.ini``, no ``[pytest]`` or ``[tool:pytest]`` section in a
   ``setup.cfg`` or ``tox.ini``, and no ``[tool.pytest.ini_options]`` in
   ``pyproject.toml``.
7. Every test file (``test_*.py`` or ``*_test.py``) sits in a category directory,
   ``tests/<category>/``, and no test file writes a category marker by hand: the
   category is the directory.
8. No autouse fixture removes Docker containers or images, except one that first
   leaves every test without the ``requires_docker`` marker alone.

Each rule has an allowlist of today's exceptions, keyed by file and then by
item, with the change that removes it written beside it. A finding missing from
its list fails, and so does a listed item that is no longer found, so the lists
only shrink. A change that removes an exception removes its entry in the same
commit; one that must add an exception adds it with its reason.

Items name the enclosing function or class (``<module>`` at the top level) and
what was found there, never a line, so edits that only move lines leave the
lists alone. An ordinal ``#n`` counts the same finding within one scope.

Limits. Only the AST is read: nothing is imported or collected. A marker or a
private name reached through a name computed at run time is not seen, nor is a
private name read from an instance or a local alias. Rule
8 reads an autouse fixture as removing Docker objects when its body mentions
Docker (a ``docker`` name or attribute, or a string holding ``docker``) and
calls a method that removes or prunes them, such as ``remove``, or holds an
``rm``, ``rmi`` or ``prune`` string. It sees that such a fixture spares the tests
without the marker when the fixture starts with an ``if`` on
``get_closest_marker("requires_docker")`` being ``None`` that holds a ``return``,
after a bare ``yield`` or not, and nothing else; it does not see which objects are
removed. Untracked files are not read, and tracked files are read as they are in
the working tree.
"""

from __future__ import annotations

import ast
import configparser
import fnmatch
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TESTS = "tests/"
#: A spawn gets no GIT_* variable: one inherited from a git hook would point git
#: at another repository or index, and the listing must be of the tree this file
#: is in.
_GIT_ENV = {
    key: value for key, value in os.environ.items() if not key.startswith("GIT_")
}
_GIT_TIMEOUT_S = 60

CATEGORIES = (
    "unit",
    "integration",
    "e2e",
    "functional",
    "performance",
    "property_based",
)
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
#: Top-level packages of this repository: PANTHER and, on the configured
#: ``pythonpath``, the Ivy tester submodule.
IN_REPO_ROOTS = ("panther", "panther_ivy")
#: The package under ``tests/`` that test files may import helpers from, as
#: ``"tests/<name>/"``. None exists yet.
HELPER_PACKAGE: str | None = None

_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError"}
_TRUE_WORDS = {"y", "yes", "t", "true", "on", "1"}
_DOCKER_REMOVE_METHODS = {
    *("remove", "prune", "rmi"),
    *("remove_container", "remove_image", "prune_containers", "prune_images"),
}
_DOCKER_REMOVE_WORDS = {"rm", "rmi", "prune"}
#: Calls that name their target as a dotted string: ``patch``, ``patch.dict``,
#: ``patch.multiple`` and ``monkeypatch``'s string form of ``setattr``.
_PATCHERS = {"patch", "dict", "multiple", "setattr", "delattr"}
#: Calls that name an owner and an attribute string.
_ATTRIBUTE_CALLS = {"object", "setattr", "delattr", "getattr", "hasattr"}

# --- the changes that remove today's exceptions --------------------------------

_MADE_REAL = "becomes a real test of a live clause, or is deleted with its clause"
_DEAD_LINE = "the dead line goes: the test already asserts for real"
_ASSERTS_STRINGS = "asserts the strings it expects in the wrapper command"
_SWALLOWING_ARM = "the except arm that swallows the failure goes"
_FREED = "checks that the managers are freed, through weakref and gc"
_DUPLICATE = "deleted: the singleton tests already cover it"
_FAILS_LOUDLY = "goes: an in-repo import failure fails the test"
_STUB_FALLBACK = "the stub classes go: an in-repo import failure fails the test"
_SUBMODULE_CHECK = (
    "goes into the one shared check that skips when the submodule is absent"
)
_METRICS_PLUGIN = "goes when the conftest loads the metrics plugin from its real module"
_CACHE_ID_CONTRACT = "rewritten as a strict test of today's cache-id contract"
_PUBLIC_ROUTE = (
    "rewritten through the public interface, or deleted as implementation detail"
)
_PUBLIC_RESET = "goes through the class's public reset hook"
_RESET_FIXTURE = "goes into the shared fixture that snapshots and restores this state"
_HELPER_MOVE = "the imported helper moves into the helper package"
_TREE_MOVE = "moves into a category directory"
_EMPTY_FILE = "deleted: the file is empty"
_RENAMED_HELPER = "moves into the helper package, renamed so pytest stops collecting it"
_WRAPPED_HANDLER = (
    "goes when the stop-signal handler has a public name that other code can wrap"
)

# --- the allowlists: file -> item -> the change that removes it ------------------

#: Rule 1: ``assert True`` statements, by scope and ordinal.
ASSERT_TRUE: dict[str, dict[str, str]] = {
    "tests/integration/test_plugin_system_interactions.py": {
        (
            "TestPluginSystemBasicIntegration.test_service_factory_integration#1"
        ): _SWALLOWING_ARM,
        (
            "TestPluginSystemBasicIntegration.test_environment_factory_integration#1"
        ): _SWALLOWING_ARM,
        (
            "TestPluginLifecycleIntegration.test_complete_service_lifecycle#1"
        ): _SWALLOWING_ARM,
        "TestPluginSystemPerformance.test_memory_usage_stability#1": _FREED,
    },
    "tests/integration/test_simple_plugin_integration.py": {
        (
            "TestPluginSystemReliability.test_plugin_system_memory_management#1"
        ): _DUPLICATE,
    },
    (
        "tests/unit/plugins/environments/execution_environment/gperf_cpu/"
        "test_gperf_cpu.py"
    ): {
        "TestGperfCpuIntegration.test_full_workflow_simulation#1": _DEAD_LINE,
    },
    (
        "tests/unit/plugins/environments/execution_environment/gperf_heap/"
        "test_gperf_heap.py"
    ): {
        "TestGperfHeapIntegration.test_full_workflow_simulation#1": _DEAD_LINE,
    },
    "tests/unit/plugins/environments/execution_environment/helgrind/test_helgrind.py": {
        "TestHelgrindIntegration.test_full_workflow_simulation#1": _DEAD_LINE,
    },
    (
        "tests/unit/plugins/environments/execution_environment/iterations/"
        "test_iterations.py"
    ): {
        (
            "TestIterationsWrapperScriptGeneration."
            "test_wrapper_script_content_structure#1"
        ): _ASSERTS_STRINGS,
    },
    "tests/unit/plugins/environments/execution_environment/memcheck/test_memcheck.py": {
        "TestMemcheckIntegration.test_full_workflow_simulation#1": _DEAD_LINE,
    },
    "tests/unit/plugins/environments/execution_environment/strace/test_strace.py": {
        "TestStraceIntegration.test_full_workflow_simulation#1": _DEAD_LINE,
    },
    "tests/unit/test_refactoring/test_base_classes.py": {
        (
            "TestBaseEnvironmentMonitorRequirements."
            "test_base_monitor_interface_requirements#1"
        ): _MADE_REAL,
        (
            "TestBaseEnvironmentMonitorRequirements."
            "test_base_monitor_thread_management_requirements#1"
        ): _MADE_REAL,
        (
            "TestBaseEnvironmentMonitorRequirements."
            "test_base_monitor_service_state_requirements#1"
        ): _MADE_REAL,
        (
            "TestBaseEnvironmentMonitorRequirements."
            "test_base_monitor_configuration_requirements#1"
        ): _MADE_REAL,
        (
            "TestBaseNetworkResolverRequirements."
            "test_base_resolver_interface_requirements#1"
        ): _MADE_REAL,
        (
            "TestBaseNetworkResolverRequirements."
            "test_base_resolver_placeholder_requirements#1"
        ): _MADE_REAL,
        (
            "TestBaseNetworkResolverRequirements."
            "test_base_resolver_exception_handling_requirements#1"
        ): _MADE_REAL,
        (
            "TestRefactoringCompatibility.test_template_inheritance_requirements#1"
        ): _MADE_REAL,
        (
            "TestRefactoringCompatibility."
            "test_configuration_compatibility_requirements#1"
        ): _MADE_REAL,
        (
            "TestPerformanceRequirements.test_monitor_performance_requirements#1"
        ): _MADE_REAL,
        (
            "TestPerformanceRequirements.test_resolver_performance_requirements#1"
        ): _MADE_REAL,
        (
            "TestPerformanceRequirements."
            "test_template_rendering_performance_requirements#1"
        ): _MADE_REAL,
        "TestSecurityRequirements.test_template_security_requirements#1": _MADE_REAL,
        (
            "TestSecurityRequirements.test_network_resolution_security_requirements#1"
        ): _MADE_REAL,
    },
}

#: Rule 2: in-repo imports an ImportError handler or importorskip guards.
IMPORT_ERROR_SKIPS: dict[str, dict[str, str]] = {
    "tests/conftest.py": {
        "<module>: panther.metrics.pytest_plugin#1": _METRICS_PLUGIN,
    },
    "tests/functional/test_docker_image_failure_scenarios.py": {
        "<module>: panther.core.docker_builder.docker_builder#1": _FAILS_LOUDLY,
        "<module>: panther.core.exceptions.fast_fail#1": _FAILS_LOUDLY,
    },
    "tests/integration/test_docker_image_validation_integration.py": {
        "<module>: panther.core.docker_builder.docker_builder#1": _FAILS_LOUDLY,
        "<module>: panther.core.docker_builder.docker_image_cache#1": _FAILS_LOUDLY,
        "<module>: panther.core.exceptions.fast_fail#1": _FAILS_LOUDLY,
        (
            "TestLocalhostEnvironmentImageValidation.mock_localhost_environment: "
            "panther.plugins.environments.network_environment."
            "localhost_single_container.localhost_single_container#1"
        ): _FAILS_LOUDLY,
        (
            "TestEnvironmentManagerDockerMixinValidation."
            "mock_environment_docker_mixin: panther.core.docker_builder.plugin_mixin."
            "environment_manager_docker_mixin#1"
        ): _FAILS_LOUDLY,
        (
            "TestDockerComposeEnvironmentValidation.mock_docker_compose_environment: "
            "panther.plugins.environments.network_environment.docker_compose."
            "docker_compose#1"
        ): _FAILS_LOUDLY,
    },
    "tests/integration/test_plugin_system_interactions.py": {
        "<module>: panther.config.core.models.experiment#1": _STUB_FALLBACK,
        "<module>: panther.config.core.models.global_config#1": _STUB_FALLBACK,
        "<module>: panther.core.observer.management.event_manager#1": _STUB_FALLBACK,
        "<module>: panther.plugins.core.plugin_discovery#1": _STUB_FALLBACK,
        "<module>: panther.plugins.plugin_manager#1": _STUB_FALLBACK,
        "<module>: panther.plugins.protocols.config_schema#1": _STUB_FALLBACK,
        "<module>: panther.plugins.services.iut.config_schema#1": _STUB_FALLBACK,
    },
    "tests/integration/test_simple_plugin_integration.py": {
        "<module>: panther.core.observer.management.event_manager#1": _STUB_FALLBACK,
        "<module>: panther.plugins.plugin_manager#1": _STUB_FALLBACK,
    },
    "tests/unit/observers/test_storage_observer_fixes.py": {
        (
            "cleanup_singletons: panther.core.observer.impl.storage_observer#1"
        ): _FAILS_LOUDLY,
    },
    (
        "tests/unit/plugins/environments/network_environment/docker_compose/"
        "test_phase_commands_are_read_once.py"
    ): {
        (
            "test_the_ivy_testers_compile_commands_give_what_they_gave: "
            "importorskip panther.plugins.services.testers.panther_ivy."
            "ivy_command_mixin#1"
        ): _SUBMODULE_CHECK,
    },
    (
        "tests/unit/plugins/services/testers/panther_ivy/"
        "test_ivy_command_mixin_keeps_shell_command_metadata.py"
    ): {
        (
            "<module>: importorskip panther.plugins.services.testers.panther_ivy."
            "ivy_command_mixin#1"
        ): _SUBMODULE_CHECK,
    },
    (
        "tests/unit/plugins/services/testers/panther_ivy/"
        "test_ivy_compile_started_event_names_its_service.py"
    ): {
        (
            "<module>: importorskip panther.plugins.services.testers.panther_ivy."
            "panther_ivy#1"
        ): _SUBMODULE_CHECK,
    },
    "tests/unit/test_cli/test_ivy_commands.py": {
        "<module>: importorskip panther_ivy.api#1": _SUBMODULE_CHECK,
    },
    "tests/unit/test_cli/test_ivy_executor.py": {
        "<module>: importorskip panther_ivy.api#1": _SUBMODULE_CHECK,
    },
    "tests/unit/test_core/test_docker_platform_caching.py": {
        (
            "TestDockerBuilderPlatformSupport.test_docker_builder_imports: panther."
            "core.docker_builder.docker_builder#1"
        ): _FAILS_LOUDLY,
        (
            "TestDockerBuilderPlatformSupport.test_cache_key_suffix_generation: "
            "panther.core.docker_builder.docker_builder#1"
        ): _FAILS_LOUDLY,
    },
    "tests/unit/test_core/test_each_replay_saves_the_seed_of_its_ivy_tester.py": {
        (
            "<module>: importorskip panther.plugins.services.testers.panther_ivy."
            "panther_ivy#1"
        ): _SUBMODULE_CHECK,
    },
    "tests/unit/test_core/test_fix_directly.py": {
        "<module>: panther.plugins.services.service_manager_mixin#1": _FAILS_LOUDLY,
        (
            "<module>: panther.plugins.services.testers.panther_ivy.panther_ivy#1"
        ): _SUBMODULE_CHECK,
    },
    "tests/unit/test_core/test_observer_logging.py": {
        (
            "TestObserverLogging.test_real_observer_implementations: panther.core."
            "observer.impl.logger_observer#1"
        ): _FAILS_LOUDLY,
    },
    "tests/unit/test_core/test_verify_fix.py": {
        "<module>: panther.plugins.services.service_manager_mixin#1": _FAILS_LOUDLY,
        (
            "<module>: panther.plugins.services.testers.panther_ivy.panther_ivy#1"
        ): _SUBMODULE_CHECK,
    },
    "tests/unit/test_plugins/test_config_schema_registry.py": {
        (
            "TestDiscoverSiblingConfigModel."
            "test_discovers_config_class_from_real_plugin: panther.plugins.services."
            "iut.quic.picoquic.config_schema#1"
        ): _FAILS_LOUDLY,
        (
            "TestDiscoverSiblingConfigModel."
            "test_discovers_config_class_from_real_plugin: panther.plugins.services."
            "iut.quic.picoquic.picoquic_service_manager#1"
        ): _FAILS_LOUDLY,
    },
    "tests/unit/test_plugins/test_ivy_analysis_mixin.py": {
        (
            "<module>: importorskip panther.plugins.services.testers.panther_ivy."
            "ivy_analysis_mixin#1"
        ): _SUBMODULE_CHECK,
    },
    "tests/unit/test_plugins/test_services/test_iut_role_and_readiness.py": {
        (
            "build_example: importorskip panther.plugins.services.testers."
            "panther_ivy.panther_ivy#1"
        ): _SUBMODULE_CHECK,
    },
    "tests/unit/test_plugins/test_services/test_quic_iut_run_commands.py": {
        (
            "test_the_shipped_quic_go_server_reaches_the_entrypoint_beside_the_"
            "ivy_client: importorskip panther.plugins.services.testers."
            "panther_ivy.panther_ivy#1"
        ): _SUBMODULE_CHECK,
        (
            "test_the_shipped_quiche_server_reaches_the_entrypoint_beside_its_"
            "ivy_client: importorskip panther.plugins.services.testers."
            "panther_ivy.panther_ivy#1"
        ): _SUBMODULE_CHECK,
    },
    "tests/unit/test_refactoring/test_base_classes.py": {
        (
            "TestRefactoringCompatibility.test_existing_resolver_interfaces_preserved: "
            "panther.plugins.environments.network_environment.docker_compose."
            "docker_network_resolver#1"
        ): _FAILS_LOUDLY,
        (
            "TestRefactoringCompatibility.test_existing_resolver_interfaces_preserved: "
            "panther.plugins.environments.network_environment."
            "localhost_single_container.localhost_network_resolver#1"
        ): _FAILS_LOUDLY,
        (
            "TestRefactoringCompatibility.test_existing_resolver_interfaces_preserved: "
            "panther.plugins.environments.network_environment.shadow_ns."
            "shadow_network_resolver#1"
        ): _FAILS_LOUDLY,
    },
}

#: Rule 3: the root config's ``xfail_strict``, and xfails that say ``strict=False``.
NON_STRICT_XFAILS: dict[str, dict[str, str]] = {
    "tests/unit/test_core/test_docker_platform_caching.py": {
        "TestDockerPlatformCaching.test_apt_cache_platform_isolation"
        ": xfail(strict=False)#1": _CACHE_ID_CONTRACT,
        "TestDockerPlatformCaching.test_base_service_dockerfiles_specifically"
        ": xfail(strict=False)#1": _CACHE_ID_CONTRACT,
        "TestDockerPlatformCaching.test_cmake_platform_configuration"
        ": xfail(strict=False)#1": _CACHE_ID_CONTRACT,
        "TestDockerPlatformCaching.test_dockerfile_compliance_summary"
        ": xfail(strict=False)#1": _CACHE_ID_CONTRACT,
        "TestDockerPlatformCaching.test_panther_ivy_dockerfiles_specifically"
        ": xfail(strict=False)#1": _CACHE_ID_CONTRACT,
        "TestDockerPlatformCaching.test_pip_cache_platform_isolation"
        ": xfail(strict=False)#1": _CACHE_ID_CONTRACT,
        "TestDockerPlatformCaching.test_platform_cache_consistency"
        ": xfail(strict=False)#1": _CACHE_ID_CONTRACT,
        "TestDockerPlatformCaching.test_platform_specific_cache_mounts"
        ": xfail(strict=False)#1": _CACHE_ID_CONTRACT,
    },
}

#: Rule 4: private names of ``panther`` modules that tests reach.
PRIVATE_REACHES: dict[str, dict[str, str]] = {
    "tests/cli/unit/core/test_base.py": {
        (
            "TestMessageFunctions.test_success_message: panther.cli.core.base."
            "_cli_message#1"
        ): _PUBLIC_ROUTE,
        (
            "TestMessageFunctions.test_info_message: panther.cli.core.base."
            "_cli_message#1"
        ): _PUBLIC_ROUTE,
        (
            "TestMessageFunctions.test_warning_message: panther.cli.core.base."
            "_cli_message#1"
        ): _PUBLIC_ROUTE,
        (
            "TestMessageFunctions.test_error_message: panther.cli.core.base."
            "_cli_message#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/conftest.py": {
        (
            "drop_the_cli_level_mark: panther.core.utils.logger_factory."
            "LoggerFactory._config#1"
        ): _RESET_FIXTURE,
    },
    "tests/core/test_core_unit.py": {
        (
            "reset_singletons: panther.core.observer.management.event_manager."
            "EventManager._instance#1"
        ): _PUBLIC_RESET,
        (
            "reset_singletons: panther.plugins.plugin_manager.PluginManager._instance#1"
        ): _PUBLIC_RESET,
        (
            "reset_singletons: panther.plugins.plugin_manager.PluginManager."
            "_initialized#1"
        ): _PUBLIC_RESET,
        (
            "reset_singletons: panther.core.observer.factory._observer_factory#1"
        ): _RESET_FIXTURE,
    },
    "tests/integration/test_logging_quick_verify.py": {
        (
            "test_logging_system_works: panther.core.utils.logger_factory."
            "LoggerFactory._initialized#1"
        ): _PUBLIC_ROUTE,
        (
            "test_logging_system_works: panther.core.utils.logger_factory."
            "LoggerFactory._config#1"
        ): _PUBLIC_ROUTE,
    },
    (
        "tests/unit/plugins/environments/execution_environment/gperf_cpu/"
        "test_gperf_cpu.py"
    ): {
        (
            "TestGperfCpuEnvironmentInitialization.test_plugin_registration_decorator: "
            "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu."
            "GperfCpuEnvironment._PLUGIN_MANIFEST#1"
        ): _PUBLIC_ROUTE,
        (
            "TestGperfCpuEnvironmentInitialization.test_plugin_registration_decorator: "
            "panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu."
            "GperfCpuEnvironment._PLUGIN_MANIFEST#2"
        ): _PUBLIC_ROUTE,
    },
    (
        "tests/unit/plugins/environments/execution_environment/gperf_heap/"
        "test_gperf_heap.py"
    ): {
        (
            "TestGperfHeapEnvironmentInitialization."
            "test_plugin_registration_decorator: panther.plugins.environments."
            "execution_environment.gperf_heap.gperf_heap.GperfHeapEnvironment."
            "_PLUGIN_MANIFEST#1"
        ): _PUBLIC_ROUTE,
        (
            "TestGperfHeapEnvironmentInitialization."
            "test_plugin_registration_decorator: panther.plugins.environments."
            "execution_environment.gperf_heap.gperf_heap.GperfHeapEnvironment."
            "_PLUGIN_MANIFEST#2"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/plugins/environments/execution_environment/helgrind/test_helgrind.py": {
        (
            "TestHelgrindEnvironmentInitialization.test_plugin_registration_decorator: "
            "panther.plugins.environments.execution_environment.helgrind.helgrind."
            "HelgrindEnvironment._PLUGIN_MANIFEST#1"
        ): _PUBLIC_ROUTE,
        (
            "TestHelgrindEnvironmentInitialization.test_plugin_registration_decorator: "
            "panther.plugins.environments.execution_environment.helgrind.helgrind."
            "HelgrindEnvironment._PLUGIN_MANIFEST#2"
        ): _PUBLIC_ROUTE,
    },
    (
        "tests/unit/plugins/environments/execution_environment/iterations/"
        "test_iterations.py"
    ): {
        (
            "TestIterationsEnvironmentInitialization."
            "test_plugin_registration_decorator: panther.plugins.environments."
            "execution_environment.iterations.iterations.IterationsEnvironment."
            "_PLUGIN_MANIFEST#1"
        ): _PUBLIC_ROUTE,
        (
            "TestIterationsEnvironmentInitialization."
            "test_plugin_registration_decorator: panther.plugins.environments."
            "execution_environment.iterations.iterations.IterationsEnvironment."
            "_PLUGIN_MANIFEST#2"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/plugins/environments/execution_environment/memcheck/test_memcheck.py": {
        (
            "TestMemcheckEnvironmentInitialization.test_plugin_registration_decorator: "
            "panther.plugins.environments.execution_environment.memcheck.memcheck."
            "MemcheckEnvironment._PLUGIN_MANIFEST#1"
        ): _PUBLIC_ROUTE,
        (
            "TestMemcheckEnvironmentInitialization.test_plugin_registration_decorator: "
            "panther.plugins.environments.execution_environment.memcheck.memcheck."
            "MemcheckEnvironment._PLUGIN_MANIFEST#2"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/plugins/environments/execution_environment/strace/test_strace.py": {
        (
            "TestStraceEnvironmentInitialization.test_plugin_registration_decorator: "
            "panther.plugins.environments.execution_environment.strace.strace."
            "StraceEnvironment._PLUGIN_MANIFEST#1"
        ): _PUBLIC_ROUTE,
        (
            "TestStraceEnvironmentInitialization.test_plugin_registration_decorator: "
            "panther.plugins.environments.execution_environment.strace.strace."
            "StraceEnvironment._PLUGIN_MANIFEST#2"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_cli/test_build_commands.py": {
        (
            "test_clean_preserves_docs_directory: panther.cli.commands.build."
            "_clean_build_artifacts#1"
        ): _PUBLIC_ROUTE,
        (
            "test_clean_dirs_exclude_docs: panther.cli.commands.build."
            "_clean_build_artifacts#1"
        ): _PUBLIC_ROUTE,
        (
            "test_clean_dirs_rejects_entries_that_are_not_one_relative_segment: "
            "panther.tools.build_paths._reject_unsafe_segments#1"
        ): _PUBLIC_ROUTE,
        (
            "test_shipped_clean_dirs_pass_the_guard: panther.tools.build_paths."
            "_reject_unsafe_segments#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_cli/test_docs_commands.py": {
        (
            "test_reset_generated_output_preserves_docs: panther.cli.commands.docs."
            "_reset_generated_output#1"
        ): _PUBLIC_ROUTE,
        (
            "test_reset_generated_output_clears_the_rendered_site: panther.cli."
            "commands.docs._reset_generated_output#1"
        ): _PUBLIC_ROUTE,
        (
            "test_pipeline_reads_the_shared_directory_name: panther.cli.commands.docs."
            "_build_documentation#1"
        ): _PUBLIC_ROUTE,
        (
            "test_pipeline_reads_the_shared_directory_name: panther.cli.commands.docs."
            "_reset_generated_output#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_cli/test_run_failure_ends_without_empty_error_lines.py": {
        (
            "restored_factory_config: panther.core.utils.logger_factory."
            "LoggerFactory._config#1"
        ): _RESET_FIXTURE,
        (
            "restored_factory_config: panther.core.utils.logger_factory."
            "LoggerFactory._config#2"
        ): _RESET_FIXTURE,
    },
    "tests/unit/test_config/test_plugin_loader_relative_imports.py": {
        (
            "TestComputePackagePath.test_returns_none_for_standalone_file: panther."
            "plugins.core.plugin_loader_utils.PluginManagerUtils."
            "_compute_package_path#1"
        ): _PUBLIC_ROUTE,
        (
            "TestComputePackagePath.test_returns_package_name_for_single_level: "
            "panther.plugins.core.plugin_loader_utils.PluginManagerUtils."
            "_compute_package_path#1"
        ): _PUBLIC_ROUTE,
        (
            "TestComputePackagePath.test_returns_dotted_path_for_nested_package: "
            "panther.plugins.core.plugin_loader_utils.PluginManagerUtils."
            "_compute_package_path#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_core/conftest.py": {
        (
            "_forget_open_managers: panther.core.experiment_manager."
            "ExperimentManager._open_managers#1"
        ): _RESET_FIXTURE,
        (
            "_reset_all_singletons: panther.core.observer.factory._observer_factory#1"
        ): _RESET_FIXTURE,
        (
            "real_observer_factory: panther.core.observer.factory._observer_factory#1"
        ): _RESET_FIXTURE,
        (
            "real_experiment_manager: panther.core.observer.factory._observer_factory#1"
        ): _RESET_FIXTURE,
    },
    "tests/unit/test_core/test_a_runs_log_names_the_version_chosen_for_a_service.py": {
        (
            "own_process_state: panther.core.utils.logger_factory."
            "LoggerFactory._config#1"
        ): _RESET_FIXTURE,
        (
            "own_process_state: panther.core.utils.logger_factory."
            "LoggerFactory._config#2"
        ): _RESET_FIXTURE,
    },
    "tests/unit/test_core/test_docker_platform_caching.py": {
        (
            "TestDockerBuilderPlatformSupport.test_docker_builder_imports: panther."
            "core.docker_builder.docker_builder.DockerBuilder._get_cache_key_suffix#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_core/test_experiment_manager.py": {
        (
            "TestExperimentManagerInitialization.test_experiment_name_sanitization: "
            "panther.core.observer.factory._observer_factory#1"
        ): _PUBLIC_ROUTE,
        (
            "TestExperimentManagerContextManager.test_with_statement_integration: "
            "panther.core.observer.factory._observer_factory#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_core/test_experiment_manager_logging.py": {
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#1"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._root_logger_configured#1"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._config#1"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._handler_cache#1"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#2"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._root_logger_configured#2"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._config#2"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._handler_cache#2"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#3"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._root_logger_configured#3"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._config#3"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._handler_cache#3"
        ): _RESET_FIXTURE,
        (
            "TestExperimentManagerLogging."
            "test_experiment_manager_no_logging_before_init: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#1"
        ): _PUBLIC_ROUTE,
    },
    (
        "tests/unit/test_core/test_experiment_manager_relevels_file_handlers_by_"
        "its_own_runs_debug_file_logging.py"
    ): {
        (
            "restore_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._config#1"
        ): _RESET_FIXTURE,
        (
            "restore_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._config#2"
        ): _RESET_FIXTURE,
        (
            "restore_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._feature_levels#1"
        ): _RESET_FIXTURE,
        (
            "restore_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._feature_levels#2"
        ): _RESET_FIXTURE,
    },
    "tests/unit/test_core/test_handlers_added_later_reach_existing_loggers.py": {
        (
            "restored_factory_config: panther.core.utils.logger_factory."
            "LoggerFactory._config#1"
        ): _RESET_FIXTURE,
        (
            "restored_factory_config: panther.core.utils.logger_factory."
            "LoggerFactory._config#2"
        ): _RESET_FIXTURE,
    },
    "tests/unit/test_core/test_logger_factory.py": {
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._initialized#1"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._root_logger_configured#1"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._config#1"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._handler_cache#1"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._initialized#2"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._root_logger_configured#2"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._config#2"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._handler_cache#2"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._initialized#3"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._root_logger_configured#3"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._config#3"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._handler_cache#3"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._feature_levels#1"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.reset_factory: panther.core.utils.logger_factory."
            "LoggerFactory._feature_levels#2"
        ): _RESET_FIXTURE,
        (
            "TestLoggerFactory.test_initialize_default_config: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#1"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_initialize_default_config: panther.core.utils."
            "logger_factory.LoggerFactory._config#1"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_initialize_default_config: panther.core.utils."
            "logger_factory.LoggerFactory._root_logger_configured#1"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_initialize_only_once: panther.core.utils."
            "logger_factory.LoggerFactory._config#1"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_get_logger_auto_initialize: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#1"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_get_logger_auto_initialize: panther.core.utils."
            "logger_factory.LoggerFactory._config#1"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_fallback_formatter_without_colorlog: panther.core."
            "utils.logger_factory.LoggerFactory._create_formatter#1"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_handler_deduplication: panther.core.utils."
            "logger_factory.LoggerFactory._setup_root_logger#1"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_handler_deduplication: panther.core.utils."
            "logger_factory.LoggerFactory._setup_root_logger#2"
        ): _PUBLIC_ROUTE,
        (
            "TestLoggerFactory.test_thread_safety.worker: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#1"
        ): _RESET_FIXTURE,
    },
    "tests/unit/test_core/test_logging_mixin.py": {
        (
            "TestLoggerMixin.reset_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._initialized#1"
        ): _RESET_FIXTURE,
        (
            "TestLoggerMixin.reset_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._config#1"
        ): _RESET_FIXTURE,
        (
            "TestLoggerMixin.reset_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._initialized#2"
        ): _RESET_FIXTURE,
        (
            "TestLoggerMixin.reset_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._config#2"
        ): _RESET_FIXTURE,
        (
            "TestLoggerMixin.reset_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._initialized#3"
        ): _RESET_FIXTURE,
        (
            "TestLoggerMixin.reset_logger_factory: panther.core.utils.logger_factory."
            "LoggerFactory._config#3"
        ): _RESET_FIXTURE,
    },
    "tests/unit/test_core/test_metrics_export_lifecycle.py": {
        (
            "TestExperimentManagerCleanupMetricsExport."
            "test_cleanup_exports_metrics_json: panther.core.experiment_manager."
            "ExperimentManager._generate_final_log_report#1"
        ): _PUBLIC_ROUTE,
        (
            "TestExperimentManagerCleanupMetricsExport."
            "test_cleanup_exports_metrics_json: panther.core.experiment_manager."
            "ExperimentManager._generate_experiment_report#1"
        ): _PUBLIC_ROUTE,
        (
            "TestExperimentManagerCleanupMetricsExport."
            "test_cleanup_exports_metrics_json: panther.core.experiment_manager."
            "ExperimentManager._setup_observers#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_core/test_observer_logging.py": {
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#1"
        ): _RESET_FIXTURE,
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._config#1"
        ): _RESET_FIXTURE,
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._handler_cache#1"
        ): _RESET_FIXTURE,
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#2"
        ): _RESET_FIXTURE,
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._config#2"
        ): _RESET_FIXTURE,
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._handler_cache#2"
        ): _RESET_FIXTURE,
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._initialized#3"
        ): _RESET_FIXTURE,
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._config#3"
        ): _RESET_FIXTURE,
        (
            "TestObserverLogging.reset_logger_factory: panther.core.utils."
            "logger_factory.LoggerFactory._handler_cache#3"
        ): _RESET_FIXTURE,
    },
    "tests/unit/test_core/test_plugin_manager.py": {
        (
            "TestPluginManagerSingleton.test_singleton_class_variables_after_reset: "
            "panther.plugins.plugin_manager.PluginManager._instance#1"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginManagerSingleton.test_singleton_class_variables_after_reset: "
            "panther.plugins.plugin_manager.PluginManager._initialized#1"
        ): _PUBLIC_ROUTE,
    },
    (
        "tests/unit/test_core/"
        "test_statistics_display_leaves_signals_to_the_previous_handler.py"
    ): {
        (
            "wrapped_handler_method: panther.core.utils.log_statistics_display."
            "LogStatisticsDisplay._handle_stop_signal#1"
        ): _WRAPPED_HANDLER,
        (
            "wrapped_handler_method: panther.core.utils.log_statistics_display."
            "LogStatisticsDisplay._handle_stop_signal#2"
        ): _WRAPPED_HANDLER,
    },
    "tests/unit/test_plugin_manager_singleton.py": {
        (
            "TestPluginManagerSingleton.test_singleton_class_attributes: panther."
            "plugins.plugin_manager.PluginManager._instance#1"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginManagerSingleton.test_singleton_class_attributes: panther."
            "plugins.plugin_manager.PluginManager._initialized#1"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginManagerSingleton.test_singleton_class_attributes: panther."
            "plugins.plugin_manager.PluginManager._instance#2"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginManagerSingleton.test_singleton_class_attributes: panther."
            "plugins.plugin_manager.PluginManager._initialized#2"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginManagerSingleton.test_singleton_class_attributes: panther."
            "plugins.plugin_manager.PluginManager._instance#3"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginManagerSingleton.test_singleton_class_attributes: panther."
            "plugins.plugin_manager.PluginManager._instance#4"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginManagerSingleton.test_singleton_class_attributes: panther."
            "plugins.plugin_manager.PluginManager._initialized#3"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_plugins/test_config_schema_registry.py": {
        (
            "<module>: panther.plugins.core.plugin_decorators."
            "_discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
        (
            "TestDiscoverSiblingConfigModel."
            "test_returns_none_when_no_config_schema_module: panther.plugins.core."
            "plugin_decorators._discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
        (
            "TestDiscoverSiblingConfigModel.test_returns_none_for_module_without_dots: "
            "panther.plugins.core.plugin_decorators._discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
        (
            "TestDiscoverSiblingConfigModel."
            "test_discovers_config_class_from_real_plugin: panther.plugins.core."
            "plugin_decorators._discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
        (
            "TestDiscoverSiblingConfigModel.test_skips_base_plugin_config: panther."
            "plugins.core.plugin_decorators._discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
        (
            "TestRegistryLookupFunctions.test_register_plugin_populates_config_model: "
            "panther.plugins.core.plugin_decorators._discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
        (
            "TestRegistryLookupFunctions."
            "test_get_all_config_models_returns_populated_entries: panther.plugins."
            "core.plugin_decorators._discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
        (
            "TestDiscoverySiblingEdgeCases.test_returns_none_for_dotless_module: "
            "panther.plugins.core.plugin_decorators._discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
        (
            "TestDiscoverySiblingEdgeCases.test_skips_intermediate_base_classes: "
            "panther.plugins.core.plugin_decorators._discover_sibling_config_model#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_webapp/test_components.py": {
        (
            "TestStatusBadge.test_color_mapping: panther.webapp.components.status."
            "status_badge._STATUS_COLORS#1"
        ): _PUBLIC_ROUTE,
        (
            "TestStatusBadge.test_color_mapping: panther.webapp.components.status."
            "status_badge._STATUS_COLORS#2"
        ): _PUBLIC_ROUTE,
        (
            "TestStatusBadge.test_color_mapping: panther.webapp.components.status."
            "status_badge._STATUS_COLORS#3"
        ): _PUBLIC_ROUTE,
        (
            "TestStatusBadge.test_color_mapping: panther.webapp.components.status."
            "status_badge._STATUS_COLORS#4"
        ): _PUBLIC_ROUTE,
        (
            "TestStatusBadge.test_color_mapping: panther.webapp.components.status."
            "status_badge._STATUS_COLORS#5"
        ): _PUBLIC_ROUTE,
        (
            "TestStatusBadge.test_all_statuses_have_colors: panther.webapp.components."
            "status.status_badge._STATUS_COLORS#1"
        ): _PUBLIC_ROUTE,
        (
            "TestStatusBadge.test_all_statuses_have_colors: panther.webapp.components."
            "status.status_badge._STATUS_COLORS#2"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_webapp/test_config_service_enhanced.py": {
        (
            "_patch_project_root: panther.webapp.services.config_service."
            "_PROJECT_ROOT#1"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_webapp/test_plugin_forms.py": {
        (
            "TestPluginFormInfo.test_enum_extraction: panther.webapp.components.forms."
            "plugin_forms._extract_enum_choices#1"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginFormInfo.test_enum_extraction: panther.webapp.components.forms."
            "plugin_forms._extract_enum_choices#2"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginFormInfo.test_enum_extraction_optional: panther.webapp."
            "components.forms.plugin_forms._extract_enum_choices#1"
        ): _PUBLIC_ROUTE,
        (
            "TestPluginFormInfo.test_enum_extraction_optional: panther.webapp."
            "components.forms.plugin_forms._extract_enum_choices#2"
        ): _PUBLIC_ROUTE,
    },
    "tests/unit/test_webapp/test_pydantic_form.py": {
        (
            "TestTypeDetection.test_unwrap_optional_str: panther.webapp.components."
            "forms.pydantic_form.PydanticForm._unwrap_optional#1"
        ): _PUBLIC_ROUTE,
        (
            "TestTypeDetection.test_unwrap_non_optional: panther.webapp.components."
            "forms.pydantic_form.PydanticForm._unwrap_optional#1"
        ): _PUBLIC_ROUTE,
        (
            "TestTypeDetection.test_unwrap_optional_basemodel: panther.webapp."
            "components.forms.pydantic_form.PydanticForm._unwrap_optional#1"
        ): _PUBLIC_ROUTE,
        (
            "TestTypeDetection.test_find_enum_with_enum: panther.webapp.components."
            "forms.pydantic_form.PydanticForm._find_enum#1"
        ): _PUBLIC_ROUTE,
        (
            "TestTypeDetection.test_find_enum_with_non_enum: panther.webapp.components."
            "forms.pydantic_form.PydanticForm._find_enum#1"
        ): _PUBLIC_ROUTE,
        (
            "TestTypeDetection.test_find_enum_with_non_enum: panther.webapp.components."
            "forms.pydantic_form.PydanticForm._find_enum#2"
        ): _PUBLIC_ROUTE,
        (
            "TestTypeDetection.test_find_enum_with_basemodel: panther.webapp."
            "components.forms.pydantic_form.PydanticForm._find_enum#1"
        ): _PUBLIC_ROUTE,
    },
}

#: Rule 5: imports of modules of ``tests/`` outside the helper package.
TESTS_INTERNAL_IMPORTS: dict[str, dict[str, str]] = {
    "tests/integration/test_dashboard_browser.py": {
        "<module>: tests/integration/conftest.py#1": _HELPER_MOVE,
    },
    "tests/integration/test_plugins_browser.py": {
        "<module>: tests/integration/conftest.py#1": _HELPER_MOVE,
    },
    "tests/unit/plugins/services/iut/quic/"
    "test_quiche_and_quinn_build_from_a_lock_file.py": {
        "<module>: tests/_dockerfile_text.py#1": _HELPER_MOVE,
    },
    "tests/unit/test_core/test_debug_cflags_build_arg.py": {
        "<module>: tests/_dockerfile_text.py#1": _HELPER_MOVE,
    },
    "tests/unit/test_core/test_source_repository_build_arg.py": {
        "<module>: tests/_dockerfile_text.py#1": _HELPER_MOVE,
    },
    "tests/unit/test_plugins/test_services/test_service_build_files_text.py": {
        "<module>: tests/_dockerfile_text.py#1": _HELPER_MOVE,
    },
    "tests/unit/test_silent_broad_handlers.py": {
        "<module>: tests/_silent_handlers.py#1": _HELPER_MOVE,
    },
}

#: Rule 6: pytest configurations other than the root ``pytest.ini``.
EXTRA_CONFIGS: dict[str, dict[str, str]] = {}

#: Rule 7: test files outside a category directory.
UNCATEGORISED_FILES: dict[str, dict[str, str]] = {
    "tests/cli/integration/test_cli_workflows.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/cli/unit/commands/test_all_commands.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/cli/unit/commands/test_config.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/cli/unit/commands/test_config_path_type.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/cli/unit/commands/test_plugins.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/cli/unit/commands/test_run.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/cli/unit/commands/test_tutorial.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/cli/unit/core/test_base.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/cli/unit/core/test_main.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/config/test_base_config_comprehensive.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/config/test_complete_config_suite.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/config/test_experiment_config_actual.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/config/test_global_config_working.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/core/test_core_unit.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/fixtures/test_output_recorder.py": {
        "outside a category directory": _RENAMED_HELPER,
    },
    "tests/plugins/services/iut/bgp/test_frr_bgp_peer_discovery.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/plugins/services/iut/quic/test_picoquic_cert_params.py": {
        "outside a category directory": _EMPTY_FILE,
    },
    "tests/plugins/services/iut/quic/test_picoquic_templates.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/plugins/services/test_template_rendering.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/plugins/services/testers/panther_ivy/test_template.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/plugins/test_enhanced_panther_ivy.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/plugins/test_picoquic_service_manager.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/plugins/test_template_filters.py": {
        "outside a category directory": _TREE_MOVE,
    },
    "tests/tests_ressources/tester_ivy_check_availaible_test.py": {
        "outside a category directory": _TREE_MOVE,
    },
}

#: Rule 7: category markers written by hand in test files.
HAND_WRITTEN_CATEGORY_MARKERS: dict[str, dict[str, str]] = {}

#: Rule 8: autouse fixtures that remove Docker containers or images also for a test
#: without the ``requires_docker`` marker.
DOCKER_REMOVING_FIXTURES: dict[str, dict[str, str]] = {}


# --- reading the tracked files -----------------------------------------------------


def _tracked_files() -> list[str]:
    """Return every path git tracks in this repository that is a file on disk.

    Returns:
        Paths relative to the repository root, sorted. A submodule's gitlink
        is a directory and is left out.
    """
    done = subprocess.run(
        ["git", "ls-files", "-z", "--cached"],
        cwd=_REPO_ROOT,
        env=_GIT_ENV,
        capture_output=True,
        timeout=_GIT_TIMEOUT_S,
        check=False,
    )
    assert done.returncode == 0, (
        f"git ls-files failed in {_REPO_ROOT}, so the suite cannot be read: "
        + done.stderr.decode(errors="replace")
    )
    names = {os.fsdecode(name) for name in done.stdout.split(b"\0") if name}
    return sorted(name for name in names if (_REPO_ROOT / name).is_file())


def is_test_file(path: str) -> bool:
    """Return True for a path under ``tests/`` that pytest collects as a test file.

    Args:
        path: A path relative to the repository root.

    Returns:
        Whether its basename matches one of ``TEST_FILE_PATTERNS``.
    """
    name = path.rsplit("/", 1)[-1]
    return path.startswith(_TESTS) and any(
        fnmatch.fnmatchcase(name, pattern) for pattern in TEST_FILE_PATTERNS
    )


@dataclass
class Reading:
    """What one pass over the tracked files found."""

    #: Every tracked file path, relative to the repository root.
    tracked: set[str]
    #: Each tracked ``tests/**/*.py`` file's parsed module.
    modules: dict[str, ast.Module]
    #: Tracked ``tests/**/*.py`` files that do not parse, with the error.
    unparsable: dict[str, str]


def read_tracked(root: Path, tracked: list[str]) -> Reading:
    """Parse every tracked Python file under ``tests/``.

    Args:
        root: The repository root the paths are relative to.
        tracked: Tracked file paths, relative to ``root``.

    Returns:
        The tracked set, the parsed modules and the files that did not parse.
    """
    modules: dict[str, ast.Module] = {}
    unparsable: dict[str, str] = {}
    for path in tracked:
        if not (path.startswith(_TESTS) and path.endswith(".py")):
            continue
        source = (root / path).read_text(encoding="utf-8")
        try:
            modules[path] = ast.parse(source, filename=path)
        except SyntaxError as error:
            unparsable[path] = f"{error.msg} (line {error.lineno})"
    return Reading(tracked=set(tracked), modules=modules, unparsable=unparsable)


@pytest.fixture(scope="module")
def reading() -> Reading:
    """Read the tracked files once for the module."""
    return read_tracked(_REPO_ROOT, _tracked_files())


# --- AST helpers -------------------------------------------------------------------

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def walk_scoped(tree: ast.AST) -> Iterator[tuple[str, ast.AST]]:
    """Yield every node below ``tree`` with the dotted name of its scope.

    A ``def`` or ``class`` statement, its decorators and its body belong to the
    scope it opens.

    Args:
        tree: The node to walk, usually a parsed module.

    Yields:
        ``(scope, node)`` pairs in source order; ``scope`` is ``<module>`` at
        the top level.
    """

    def visit(node: ast.AST, scope: tuple[str, ...]) -> Iterator[tuple[str, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            inner = scope + (child.name,) if isinstance(child, _SCOPES) else scope
            yield ".".join(inner) or "<module>", child
            yield from visit(child, inner)

    yield from visit(tree, ())


def _walk_outside_defs(node: ast.AST) -> Iterator[ast.AST]:
    """Yield ``node`` and its descendants, without entering a nested def or class."""
    yield node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, _SCOPES):
            yield from _walk_outside_defs(child)


def _terminal_name(node: ast.AST) -> str | None:
    """Return the last name of a ``Name`` or ``Attribute`` chain, else None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _dotted(node: ast.AST) -> list[str] | None:
    """Return ``a.b.c`` as ``["a", "b", "c"]``, or None for any other expression."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return parts[::-1]


def _is_private(name: str) -> bool:
    """Return True for ``_x`` and ``__x``, but not for a dunder such as ``__init__``."""
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _in_repo(module: str | None) -> bool:
    """Return True when a dotted module name starts at one of ``IN_REPO_ROOTS``."""
    return bool(module) and module.split(".")[0] in IN_REPO_ROOTS


def _string(node: ast.AST | None) -> str | None:
    """Return a string constant's value, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _ordinals(found: list[tuple[str, str, int]]) -> dict[str, int]:
    """Number repeated ``(scope, what)`` findings in line order.

    Args:
        found: ``(scope, what, line)`` triples.

    Returns:
        ``"<scope>: <what>#<n>"`` (``"<scope>#<n>"`` when ``what`` is empty)
        mapped to its line.
    """
    seen: dict[tuple[str, str], int] = {}
    items: dict[str, int] = {}
    for scope, what, line in sorted(found, key=lambda triple: triple[2]):
        seen[(scope, what)] = seen.get((scope, what), 0) + 1
        label = f"{scope}: {what}" if what else scope
        items[f"{label}#{seen[(scope, what)]}"] = line
    return items


Findings = dict[str, dict[str, int]]


def _add(findings: Findings, path: str, items: dict[str, int]) -> None:
    """Record ``items`` under ``path`` when there are any."""
    if items:
        findings.setdefault(path, {}).update(items)


# --- rule 1: no assert True ----------------------------------------------------------


def find_assert_true(modules: dict[str, ast.Module]) -> Findings:
    """Find every ``assert True`` statement.

    Args:
        modules: Parsed modules by path.

    Returns:
        Path -> ``"<scope>#<n>"`` -> line.
    """
    findings: Findings = {}
    for path, tree in modules.items():
        found = [
            (scope, "", node.lineno)
            for scope, node in walk_scoped(tree)
            if isinstance(node, ast.Assert)
            and isinstance(node.test, ast.Constant)
            and node.test.value is True
        ]
        _add(findings, path, _ordinals(found))
    return findings


# --- rule 2: no ImportError skip of an in-repo import ---------------------------------


def _hides_import_error(handler: ast.ExceptHandler) -> bool:
    """Return True when an ``except`` clause catches an import failure and goes on.

    It names ImportError or ModuleNotFoundError, and its body neither raises
    nor calls ``fail``: a skip, a stub or a flag all go on.
    """
    if handler.type is None:
        return False
    nodes = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    if not any(_terminal_name(node) in _IMPORT_ERRORS for node in nodes):
        return False
    return not any(
        isinstance(node, ast.Raise)
        or (isinstance(node, ast.Call) and _terminal_name(node.func) == "fail")
        for statement in handler.body
        for node in _walk_outside_defs(statement)
    )


def _in_repo_imports(node: ast.AST) -> list[str]:
    """Return the in-repo modules an import statement or import call names."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names if _in_repo(alias.name)]
    if isinstance(node, ast.ImportFrom):
        return [node.module] if node.level == 0 and _in_repo(node.module) else []
    if isinstance(node, ast.Call) and _terminal_name(node.func) in {
        "import_module",
        "__import__",
    }:
        module = _string(node.args[0]) if node.args else None
        return [module] if _in_repo(module) else []
    return []


def find_import_error_skips(modules: dict[str, ast.Module]) -> Findings:
    """Find in-repo imports guarded by an ImportError handler or importorskip.

    Args:
        modules: Parsed modules by path.

    Returns:
        Path -> ``"<scope>: <module>#<n>"`` (or ``importorskip <module>``) -> line.
    """
    findings: Findings = {}
    try_types = tuple(
        kind for kind in (ast.Try, getattr(ast, "TryStar", None)) if kind is not None
    )
    for path, tree in modules.items():
        found: list[tuple[str, str, int]] = []
        for scope, node in walk_scoped(tree):
            if isinstance(node, try_types) and any(
                _hides_import_error(handler) for handler in node.handlers
            ):
                for statement in node.body:
                    for inner in _walk_outside_defs(statement):
                        for module in _in_repo_imports(inner):
                            found.append((scope, module, inner.lineno))
            elif (
                isinstance(node, ast.Call)
                and _terminal_name(node.func) == "importorskip"
                and node.args
                and _in_repo(_string(node.args[0]))
            ):
                found.append(
                    (scope, f"importorskip {_string(node.args[0])}", node.lineno)
                )
        _add(findings, path, _ordinals(found))
    return findings


# --- rule 3: strict xfails ------------------------------------------------------------


def _root_config_sets_xfail_strict(root: Path) -> bool:
    """Return True when the root ``pytest.ini`` sets ``xfail_strict`` to true."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(root / "pytest.ini", encoding="utf-8")
    value = parser.get("pytest", "xfail_strict", fallback="")
    return value.strip().lower() in _TRUE_WORDS


def find_non_strict_xfails(
    modules: dict[str, ast.Module], root: Path, tracked: set[str]
) -> Findings:
    """Find an unset ``xfail_strict`` and every xfail that says ``strict=False``.

    Args:
        modules: Parsed modules by path.
        root: The repository root.
        tracked: Tracked file paths.

    Returns:
        Path -> item -> line; the config's item is ``xfail_strict is not true``.
    """
    findings: Findings = {}
    if "pytest.ini" in tracked and not _root_config_sets_xfail_strict(root):
        findings["pytest.ini"] = {"xfail_strict is not true": 0}
    for path, tree in modules.items():
        found = [
            (scope, "xfail(strict=False)", node.lineno)
            for scope, node in walk_scoped(tree)
            if isinstance(node, ast.Call)
            and _terminal_name(node.func) == "xfail"
            and any(
                keyword.arg == "strict"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is False
                for keyword in node.keywords
            )
        ]
        _add(findings, path, _ordinals(found))
    return findings


# --- rule 4: no private reach ---------------------------------------------------------


def _in_repo_bindings(tree: ast.Module) -> dict[str, str]:
    """Map each name an in-repo import binds, anywhere in the file, to its target."""
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _in_repo(alias.name):
                    continue
                if alias.asname:
                    bound[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    bound[root] = root
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if _in_repo(node.module):
                for alias in node.names:
                    if alias.name != "*":
                        bound[alias.asname or alias.name] = (
                            f"{node.module}.{alias.name}"
                        )
    return bound


def _private_prefix(parts: list[str]) -> str | None:
    """Return ``parts`` joined up to and including its first private name, else None."""
    for index, part in enumerate(parts):
        if index and _is_private(part):
            return ".".join(parts[: index + 1])
    return None


def _resolve(node: ast.AST, bound: dict[str, str]) -> list[str] | None:
    """Resolve a dotted expression rooted at an in-repo binding to its full parts."""
    parts = _dotted(node)
    if not parts or parts[0] not in bound:
        return None
    return bound[parts[0]].split(".") + parts[1:]


def find_private_reaches(modules: dict[str, ast.Module]) -> Findings:
    """Find every reach into a private name of an in-repo module.

    Args:
        modules: Parsed modules by path.

    Returns:
        Path -> ``"<scope>: <dotted target>#<n>"`` -> line.
    """
    findings: Findings = {}
    for path, tree in modules.items():
        bound = _in_repo_bindings(tree)
        # Only the outermost attribute of a chain is read, so ``a._b.c`` counts once.
        inner = {
            id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)
        }
        found: list[tuple[str, str, int]] = []
        for scope, node in walk_scoped(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                if _in_repo(node.module):
                    for alias in node.names:
                        if _is_private(alias.name):
                            found.append(
                                (scope, f"{node.module}.{alias.name}", node.lineno)
                            )
            elif isinstance(node, (ast.Attribute, ast.Name)) and id(node) not in inner:
                parts = _resolve(node, bound)
                target = _private_prefix(parts) if parts else None
                if target:
                    found.append((scope, target, node.lineno))
            elif isinstance(node, ast.Call):
                found.extend(
                    (scope, target, node.lineno)
                    for target in _patched_private_targets(node, bound)
                )
        _add(findings, path, _ordinals(found))
    return findings


def _patched_private_targets(call: ast.Call, bound: dict[str, str]) -> list[str]:
    """Return the private in-repo targets a patch, setattr or getattr call names.

    ``patch("panther.m._x")`` names its target as a dotted string;
    ``patch.object``, ``setattr``, ``delattr``, ``getattr`` and ``hasattr``
    name an owner and an attribute string.
    """
    name = _terminal_name(call.func)
    if name not in _PATCHERS | _ATTRIBUTE_CALLS or not call.args:
        return []
    first = _string(call.args[0])
    if first is not None:
        if name not in _PATCHERS or not _in_repo(first):
            return []
        target = _private_prefix(first.split("."))
        return [target] if target else []
    if name in _ATTRIBUTE_CALLS and len(call.args) > 1:
        attribute = _string(call.args[1])
        owner = _resolve(call.args[0], bound)
        if attribute and owner and _is_private(attribute):
            if _private_prefix(owner):
                return []  # the owner expression already counts as a reach
            return [".".join(owner + [attribute])]
    return []


# --- rule 5: no import of a test file, a conftest or a tests module -------------------


def _module_file(parts: list[str], tracked: set[str]) -> str | None:
    """Return the tracked file a dotted module path lives in, else None."""
    base = "/".join(parts)
    return next(
        (name for name in (f"{base}.py", f"{base}/__init__.py") if name in tracked),
        None,
    )


def _tests_module(
    path: str, module: list[str], level: int, tracked: set[str]
) -> list[str] | None:
    """Return a module's parts from the repository root when it is under ``tests/``.

    Args:
        path: The importing file, relative to the repository root.
        module: The imported module's dotted parts, as written.
        level: The number of leading dots of a relative import.
        tracked: Tracked file paths.

    Returns:
        The parts from the repository root, or None for a module outside
        ``tests/``. A bare ``conftest`` or a bare name of a file beside the
        importer counts: pytest puts a test file's directory on ``sys.path``.
    """
    directory = path.split("/")[:-1]
    if level:
        return directory[: len(directory) - (level - 1)] + module
    if not module:
        return None
    if module[0] == "tests":
        return module
    if module[0] == "conftest" or _module_file(directory + module[:1], tracked):
        return directory + module
    return None


def _tests_import_targets(path: str, node: ast.AST, tracked: set[str]) -> list[str]:
    """Return what one import statement of a ``tests/`` file takes from ``tests/``.

    Args:
        path: The importing file, relative to the repository root.
        node: An ``Import`` or ``ImportFrom`` statement.
        tracked: Tracked file paths.

    Returns:
        Each distinct tracked file the statement imports, or the dotted module
        name where it names a ``tests`` module that resolves to no file.
    """
    targets: list[str] = []
    if isinstance(node, ast.Import):
        wanted = [(alias.name.split("."), 0, None) for alias in node.names]
    elif isinstance(node, ast.ImportFrom):
        module = node.module.split(".") if node.module else []
        wanted = [(module, node.level, alias.name) for alias in node.names]
    else:
        return targets
    for module, level, name in wanted:
        parts = _tests_module(path, module, level, tracked)
        if parts is None:
            continue
        submodule = _module_file(parts + [name], tracked) if name else None
        target = submodule or _module_file(parts, tracked) or ".".join(parts)
        if target not in targets:
            targets.append(target)
    return targets


def find_tests_internal_imports(
    modules: dict[str, ast.Module], tracked: set[str]
) -> Findings:
    """Find every import of a ``tests/`` module from outside the helper package.

    Args:
        modules: Parsed modules by path.
        tracked: Tracked file paths.

    Returns:
        Path -> ``"<scope>: <imported file>#<n>"`` -> line.
    """
    findings: Findings = {}
    for path, tree in modules.items():
        found = []
        for scope, node in walk_scoped(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for target in _tests_import_targets(path, node, tracked):
                if HELPER_PACKAGE and target.startswith(HELPER_PACKAGE):
                    continue
                found.append((scope, target, node.lineno))
        _add(findings, path, _ordinals(found))
    return findings


# --- rule 6: one pytest configuration -------------------------------------------------


def _has_section_line(root: Path, path: str, headers: set[str]) -> int:
    """Return the line of the first of ``headers`` in a file, or 0 when absent."""
    lines = (root / path).read_text(encoding="utf-8").splitlines()
    return next(
        (number for number, line in enumerate(lines, 1) if line.strip() in headers), 0
    )


def find_extra_configs(root: Path, tracked: set[str]) -> Findings:
    """Find every pytest configuration other than the root ``pytest.ini``.

    Args:
        root: The repository root.
        tracked: Tracked file paths.

    Returns:
        Path -> the section or file found -> line.
    """
    findings: Findings = {}
    for path in sorted(tracked):
        name = path.rsplit("/", 1)[-1]
        if name == "pytest.ini" and path != "pytest.ini":
            findings[path] = {"pytest.ini": 1}
        elif name in {"setup.cfg", "tox.ini"}:
            line = _has_section_line(root, path, {"[pytest]", "[tool:pytest]"})
            if line:
                findings[path] = {"pytest section": line}
        elif path == "pyproject.toml":
            line = _has_section_line(
                root, path, {"[tool.pytest.ini_options]", "[tool.pytest]"}
            )
            if line:
                findings[path] = {"[tool.pytest.ini_options]": line}
    return findings


# --- rule 7: a test's category is its directory ---------------------------------------


def find_uncategorised_files(tracked: set[str]) -> Findings:
    """Find every test file outside ``tests/<category>/``.

    Args:
        tracked: Tracked file paths.

    Returns:
        Path -> ``outside a category directory`` -> 0.
    """
    return {
        path: {"outside a category directory": 0}
        for path in sorted(tracked)
        if is_test_file(path) and path.split("/")[1] not in CATEGORIES
    }


def find_hand_written_category_markers(modules: dict[str, ast.Module]) -> Findings:
    """Find every category marker written in a test file.

    Args:
        modules: Parsed modules by path.

    Returns:
        Path -> ``mark.<category>`` -> its first line.
    """
    findings: Findings = {}
    for path, tree in modules.items():
        if not is_test_file(path):
            continue
        items: dict[str, int] = {}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr in CATEGORIES
                and _terminal_name(node.value) == "mark"
            ):
                key = f"mark.{node.attr}"
                items[key] = min(items.get(key, node.lineno), node.lineno)
        _add(findings, path, items)
    return findings


# --- rule 8: no autouse fixture removes Docker objects for every test -----------------


def _is_autouse_fixture(node: ast.AST) -> bool:
    """Return True for a def decorated with ``fixture(..., autouse=True)``."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    return any(
        isinstance(decorator, ast.Call)
        and _terminal_name(decorator.func) == "fixture"
        and any(
            keyword.arg == "autouse"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in decorator.keywords
        )
        for decorator in node.decorator_list
    )


def _removes_docker_objects(fixture: ast.AST) -> bool:
    """Return True when a fixture body mentions Docker and removes something."""
    mentions_docker = False
    removes = False
    for node in ast.walk(fixture):
        text = _string(node)
        if _terminal_name(node) == "docker" or (text and "docker" in text.lower()):
            mentions_docker = True
        if isinstance(node, ast.Call) and _terminal_name(node.func) in (
            _DOCKER_REMOVE_METHODS
        ):
            removes = True
        if text is not None and text.strip().lower() in _DOCKER_REMOVE_WORDS:
            removes = True
    return mentions_docker and removes


def _spares_tests_without_the_docker_marker(fixture: ast.FunctionDef) -> bool:
    """Return True when a fixture's first statement returns for an unmarked test."""
    body = fixture.body[1:] if ast.get_docstring(fixture) else fixture.body
    first = body[0] if body else None
    if not isinstance(first, ast.If):
        return False
    if [ast.unparse(line) for line in first.body] not in (
        ["return"],
        ["yield", "return"],
    ):
        return False
    test = first.test
    return (
        isinstance(test, ast.Compare)
        and [type(operator) for operator in test.ops] == [ast.Is]
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
        and isinstance(test.left, ast.Call)
        and _terminal_name(test.left.func) == "get_closest_marker"
        and [_string(argument) for argument in test.left.args] == ["requires_docker"]
    )


def find_docker_removing_fixtures(modules: dict[str, ast.Module]) -> Findings:
    """Find every autouse fixture that removes Docker objects for any test.

    One that first leaves every test without the ``requires_docker`` marker alone
    does not count.

    Args:
        modules: Parsed modules by path.

    Returns:
        Path -> ``"<scope>"`` (the fixture's qualified name) -> line.
    """
    findings: Findings = {}
    for path, tree in modules.items():
        items = {
            scope: node.lineno
            for scope, node in walk_scoped(tree)
            if _is_autouse_fixture(node)
            and _removes_docker_objects(node)
            and not _spares_tests_without_the_docker_marker(node)
        }
        _add(findings, path, items)
    return findings


# --- the rules ------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    """One structure rule: its allowlist, its finder and the way out of a finding."""

    name: str
    allowlist: dict[str, dict[str, str]]
    find: Callable[[Reading], Findings]
    fix: str


RULES = (
    Rule(
        "ASSERT_TRUE",
        ASSERT_TRUE,
        lambda reading: find_assert_true(reading.modules),
        "assert what the test checks, or delete the line",
    ),
    Rule(
        "IMPORT_ERROR_SKIPS",
        IMPORT_ERROR_SKIPS,
        lambda reading: find_import_error_skips(reading.modules),
        "import it plainly, so a failure fails the test",
    ),
    Rule(
        "NON_STRICT_XFAILS",
        NON_STRICT_XFAILS,
        lambda reading: find_non_strict_xfails(
            reading.modules, _REPO_ROOT, reading.tracked
        ),
        "make the xfail strict, and set xfail_strict = true in the root pytest.ini",
    ),
    Rule(
        "PRIVATE_REACHES",
        PRIVATE_REACHES,
        lambda reading: find_private_reaches(reading.modules),
        "test through the public interface",
    ),
    Rule(
        "TESTS_INTERNAL_IMPORTS",
        TESTS_INTERNAL_IMPORTS,
        lambda reading: find_tests_internal_imports(reading.modules, reading.tracked),
        "share it through a conftest fixture, or take it from the helper package",
    ),
    Rule(
        "EXTRA_CONFIGS",
        EXTRA_CONFIGS,
        lambda reading: find_extra_configs(_REPO_ROOT, reading.tracked),
        "move its settings into the root pytest.ini",
    ),
    Rule(
        "UNCATEGORISED_FILES",
        UNCATEGORISED_FILES,
        lambda reading: find_uncategorised_files(reading.tracked),
        "move it under tests/<category>/: " + ", ".join(CATEGORIES),
    ),
    Rule(
        "HAND_WRITTEN_CATEGORY_MARKERS",
        HAND_WRITTEN_CATEGORY_MARKERS,
        lambda reading: find_hand_written_category_markers(reading.modules),
        "delete the marker: the directory gives the category",
    ),
    Rule(
        "DOCKER_REMOVING_FIXTURES",
        DOCKER_REMOVING_FIXTURES,
        lambda reading: find_docker_removing_fixtures(reading.modules),
        "remove only what the test made, and only for requires_docker tests",
    ),
)


def _keys(sets: dict[str, dict[str, object]]) -> set[tuple[str, str]]:
    return {(path, item) for path, items in sets.items() for item in items}


@pytest.mark.parametrize("rule", RULES, ids=[rule.name for rule in RULES])
def test_every_finding_is_on_its_allowlist(rule: Rule, reading: Reading) -> None:
    """A new exception to a rule fails, naming the file, the item and the way out."""
    found = rule.find(reading)
    new = sorted(_keys(found) - _keys(rule.allowlist))
    lines = [
        f"{path}:{found[path][item] or ''}: {item}: {rule.fix}; or, if a planned "
        f"change removes it, add it to {rule.name} with that change written beside it."
        for path, item in new
    ]
    assert not lines, "\n".join(lines)


@pytest.mark.parametrize("rule", RULES, ids=[rule.name for rule in RULES])
def test_every_allowlisted_item_is_still_found(rule: Rule, reading: Reading) -> None:
    """A listed item that is no longer found fails, so an allowlist only shrinks."""
    stale = sorted(_keys(rule.allowlist) - _keys(rule.find(reading)))
    lines = [
        f"{path}: {item}: listed in {rule.name}, but no longer found; remove the entry."
        for path, item in stale
    ]
    assert not lines, "\n".join(lines)


def test_every_allowlisted_item_says_what_removes_it() -> None:
    """The change written beside an entry is never blank."""
    blank = [
        f"{rule.name}: {path}: {item}"
        for rule in RULES
        for path, items in rule.allowlist.items()
        for item, reason in items.items()
        if not reason.strip()
    ]
    assert not blank, "\n".join(blank)


def test_the_root_pytest_ini_is_tracked(reading: Reading) -> None:
    """The one configuration exists at the root."""
    assert "pytest.ini" in reading.tracked


def test_the_reading_covers_the_tracked_tests(reading: Reading) -> None:
    """The listing found this file and parsed every tracked test module."""
    assert (
        Path(__file__).resolve().relative_to(_REPO_ROOT).as_posix() in reading.modules
    )
    assert not reading.unparsable, "\n".join(
        f"{path}: {error}" for path, error in sorted(reading.unparsable.items())
    )


# --- the finders on small sources --------------------------------------------------

_SNIPPET = "tests/unit/test_snippet.py"


def _items(finder: Callable[..., Findings], source: str, *args: object) -> set[str]:
    """Run a finder over one snippet module and return the items it found."""
    found = finder({_SNIPPET: ast.parse(source)}, *args)
    return set(found.get(_SNIPPET, {}))


@pytest.mark.parametrize(
    ("source", "items"),
    [
        ("def test_a():\n    assert True\n", {"test_a#1"}),
        (
            "def test_a():\n    assert True, 'x'\n    assert True\n",
            {"test_a#1", "test_a#2"},
        ),
        ("def test_a():\n    assert flag is True\n", set()),
        (
            "class TestA:\n    def test_b(self):\n        try:\n            go()\n"
            "        except OSError:\n            assert True\n",
            {"TestA.test_b#1"},
        ),
    ],
)
def test_assert_true_is_found_by_scope_and_ordinal(source, items):
    """Every literal ``assert True`` counts; a real comparison does not."""
    assert _items(find_assert_true, source) == items


@pytest.mark.parametrize(
    ("handler", "items"),
    [
        ("pytest.skip('gone')", {"<module>: panther.core#1"}),
        ("FLAG = False", {"<module>: panther.core#1"}),
        ("pytest.fail('gone')", set()),
        ("raise", set()),
    ],
)
def test_an_import_error_handler_counts_when_it_goes_on(handler, items):
    """A skip, a flag or a stub hides the failure; a fail or a raise does not."""
    source = f"try:\n    import panther.core\nexcept ImportError:\n    {handler}\n"
    assert _items(find_import_error_skips, source) == items


def test_an_outside_import_and_an_importorskip_read_as_ruled():
    """A third-party guard is not the rule's business; an in-repo importorskip is."""
    outside = "try:\n    import docker\nexcept ImportError:\n    pass\n"
    assert _items(find_import_error_skips, outside) == set()
    skip = "api = pytest.importorskip('panther_ivy.api')\n"
    assert _items(find_import_error_skips, skip) == {
        "<module>: importorskip panther_ivy.api#1"
    }


def test_only_an_explicit_strict_false_xfail_is_found(tmp_path):
    """``strict=False`` counts; a bare or strict xfail is left to the config."""
    source = (
        "@pytest.mark.xfail(strict=False)\ndef test_a(): ...\n"
        "@pytest.mark.xfail(strict=True)\ndef test_b(): ...\n"
        "@pytest.mark.xfail\ndef test_c(): ...\n"
    )
    assert _items(find_non_strict_xfails, source, tmp_path, set()) == {
        "test_a: xfail(strict=False)#1"
    }


def test_the_root_config_must_set_xfail_strict(tmp_path):
    """An unset ``xfail_strict`` is found; ``true`` is not."""
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
    unset = find_non_strict_xfails({}, tmp_path, {"pytest.ini"})
    assert unset == {"pytest.ini": {"xfail_strict is not true": 0}}
    (tmp_path / "pytest.ini").write_text("[pytest]\nxfail_strict = true\n", "utf-8")
    assert find_non_strict_xfails({}, tmp_path, {"pytest.ini"}) == {}


@pytest.mark.parametrize(
    ("source", "items"),
    [
        ("from panther.m import _x\n", {"<module>: panther.m._x#1"}),
        (
            "from panther.m import C\ndef f():\n    return C._y.z\n",
            {"f: panther.m.C._y#1"},
        ),
        ("import panther.m as m\nm._z = 1\n", {"<module>: panther.m._z#1"}),
        ("from panther.m import C\nC().x._y\nobj._y\nC.__name__\n", set()),
        ("patch('panther.m.C._w')\n", {"<module>: panther.m.C._w#1"}),
        (
            "from panther.m import C\npatch.object(C, '_v')\nhasattr(C, '_u')\n",
            {"<module>: panther.m.C._v#1", "<module>: panther.m.C._u#1"},
        ),
        ("from os import _exit\nos._exit\n", set()),
    ],
)
def test_a_private_reach_is_read_as_its_dotted_target(source, items):
    """Imports, class and module attributes, patch strings and owners count."""
    assert _items(find_private_reaches, source) == items


def test_a_tests_import_resolves_to_the_file_it_takes():
    """A conftest, a test file or a helper of ``tests/`` counts; others do not."""
    tracked = {
        "tests/integration/conftest.py",
        "tests/_helper.py",
        "tests/unit/test_snippet.py",
    }
    source = (
        "from tests.integration.conftest import Fake\n"
        "from tests._helper import a, b\n"
        "from conftest import c\n"
        "import pytest\n"
    )
    assert _items(find_tests_internal_imports, source, tracked) == {
        "<module>: tests/integration/conftest.py#1",
        "<module>: tests/_helper.py#1",
        "<module>: tests.unit.conftest#1",
    }


def test_a_category_marker_and_a_stray_test_file_are_found():
    """A ``mark.<category>`` counts; ``mark.slow`` does not; files sit by category."""
    source = "pytestmark = [pytest.mark.unit, pytest.mark.slow]\n"
    assert _items(find_hand_written_category_markers, source) == {"mark.unit"}
    tracked = {"tests/unit/test_a.py", "tests/test_b.py", "tests/cli/c_test.py"}
    assert set(find_uncategorised_files(tracked)) == {
        "tests/test_b.py",
        "tests/cli/c_test.py",
    }


@pytest.mark.parametrize("call", ["images.remove", "api.remove_image"])
@pytest.mark.parametrize(
    ("decorator", "items"),
    [("@pytest.fixture(autouse=True)", {"clean"}), ("@pytest.fixture", set())],
)
def test_an_autouse_fixture_that_removes_docker_images_is_found(decorator, items, call):
    """Only an autouse fixture that removes Docker objects counts."""
    source = (
        f"{decorator}\ndef clean():\n    yield\n"
        "    client = docker.from_env()\n"
        "    for image in client.images.list():\n"
        f"        client.{call}(image.id)\n"
    )
    assert _items(find_docker_removing_fixtures, source) == items


@pytest.mark.parametrize(
    ("first", "items"),
    [
        ('if marker("requires_docker") is None:\n        yield\n        return', set()),
        ('if marker("requires_docker") is None:\n        return', set()),
        ('if marker("requires_docker") is None:\n        yield', {"clean"}),
        (
            'if marker("requires_docker") is None:\n        yield\n'
            "        docker.from_env().containers.prune()\n        return",
            {"clean"},
        ),
        ('if marker("requires_docker") is not None:\n        return', {"clean"}),
        ('if marker("slow") is None:\n        return', {"clean"}),
        ('found = marker("requires_docker") is None', {"clean"}),
    ],
    ids=[
        "spares",
        "returns at once",
        "goes on",
        "removes first",
        "the wrong way round",
        "another marker",
        "no if",
    ],
)
def test_a_docker_cleanup_must_first_spare_the_tests_without_the_marker(first, items):
    """The fixture does not count when it starts with a return for those tests."""
    first = first.replace("marker(", "request.node.get_closest_marker(")
    source = (
        '@pytest.fixture(autouse=True)\ndef clean(request):\n    """Clean up."""\n'
        f"    {first}\n"
        "    for image in docker.from_env().images.list():\n"
        "        image.remove()\n"
    )
    assert _items(find_docker_removing_fixtures, source) == items

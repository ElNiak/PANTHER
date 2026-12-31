"""Test module for import health and circular import detection.

Each check imports its modules in a fresh interpreter, so every import is cold
and nothing it loads or sets up reaches the pytest worker: the worker keeps its
own panther modules, its ``logging.getLogger`` and its root logger's handlers.
"""

import importlib
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _import_in_a_fresh_interpreter(*module_names):
    """Import modules, in order, in a child Python started from this checkout.

    The child runs from the repository root, which puts this checkout's
    ``panther`` first on its path, and inherits this process's path as its
    ``PYTHONPATH``. A failed import fails the check with the child's traceback.

    Args:
        *module_names: Dotted names of the modules to import.

    Raises:
        AssertionError: The child exited non-zero, with its stderr as the
            message, or it imported a ``panther`` from outside this checkout.
    """
    code = (
        "import importlib\n"
        f"for name in {list(module_names)!r}:\n"
        "    importlib.import_module(name)\n"
        "import panther\n"
        "print(panther.__file__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=_REPO_ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert result.returncode == 0, result.stderr
    panther_file = Path(result.stdout.strip().splitlines()[-1]).resolve()
    assert panther_file.is_relative_to(_REPO_ROOT), (str(panther_file), _REPO_ROOT)


class TestImportHealth:
    """Test suite for import health checks."""

    def test_no_circular_imports_core(self):
        """Test that core modules can be imported without circular dependencies."""
        _import_in_a_fresh_interpreter(
            "panther.core.docker_builder.docker_builder",
            "panther.core.experiment_manager",
            "panther.config.core.manager",
            "panther.plugins.plugin_manager",
        )

    def test_package_imports(self):
        """Test that package-level imports work correctly."""
        _import_in_a_fresh_interpreter(
            "panther.core", "panther.config", "panther.plugins"
        )

    def test_main_panther_import(self):
        """Test that the main panther package can be imported."""
        _import_in_a_fresh_interpreter("panther")


#: The checks of ``TestImportHealth``, in definition order.
FRESH_IMPORT_CHECKS = [
    name for name in vars(TestImportHealth) if name.startswith("test_")
]


def _panther_modules():
    """Return this process's loaded panther modules, by name."""
    return {
        name: module
        for name, module in sys.modules.items()
        if name.startswith("panther")
    }


@pytest.mark.parametrize("check", FRESH_IMPORT_CHECKS)
def test_a_fresh_import_check_leaves_the_worker_as_it_found_it(check):
    """A check leaves this process's panther modules and logging setup as they were.

    A name bound when a later test was collected must still point at the loaded
    module, and ``logging.getLogger`` must still be the one this process's
    LoggerFactory installed, with the root logger's handlers and level kept.
    """
    importlib.import_module("panther.plugins.plugin_manager")
    modules = _panther_modules()
    get_logger = logging.getLogger
    handlers = list(logging.getLogger().handlers)
    level = logging.getLogger().level

    getattr(TestImportHealth(), check)()

    after = _panther_modules()
    assert sorted(after) == sorted(modules)
    replaced = sorted(name for name in modules if after[name] is not modules[name])
    assert not replaced, replaced
    assert logging.getLogger is get_logger
    assert logging.getLogger().handlers == handlers
    assert logging.getLogger().level == level


def test_a_failed_import_fails_the_check():
    """An import that fails in the child fails the check with the child's traceback."""
    with pytest.raises(AssertionError, match="ModuleNotFoundError"):
        _import_in_a_fresh_interpreter("panther.no_such_module")

"""The test_core teardown resets only the singletons whose module a test imported.

Importing one of the reset modules (and most ``panther.core`` modules) installs
LoggerFactory's ``logging.getLogger`` patch, which turns propagation off for every
logger made afterwards. A teardown that imported a module only to reset it would
therefore stop ``caplog`` from seeing a later test's ``logging.getLogger`` records
in a single-file run.
"""

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

CONFTEST = Path(__file__).parent / "conftest.py"
ROOT = Path(__file__).resolve().parents[3]

# Every module the teardown resets, in teardown order, with the import its guard
# starts with and the statements it runs after that import (the names as the
# conftest has them).
RESETS = (
    (
        "panther.core.docker_builder.docker_builder",
        "from panther.core.docker_builder.docker_builder import DockerBuilder",
        ("DockerBuilder.reset_singleton()",),
    ),
    (
        "panther.core.observer.management.event_manager",
        "from panther.core.observer.management.event_manager import EventManager",
        ("EventManager.reset_instance()",),
    ),
    (
        "panther.plugins.plugin_manager",
        "from panther.plugins.plugin_manager import PluginManager",
        ("PluginManager.reset_singleton()",),
    ),
    (
        "panther.core.observer.impl.storage_observer",
        "from panther.core.observer.impl.storage_observer import StorageObserver",
        ("StorageObserver.clear_instances()",),
    ),
    (
        "panther.core.observer.factory",
        "import panther.core.observer.factory as _of_mod",
        ("_of_mod._observer_factory = None",),
    ),
    (
        "panther.core.utils.log_statistics_display",
        "from panther.core.utils.log_statistics_display import display_manager",
        (
            "display_manager.stop_all_displays()",
            "display_manager.displays.clear()",
            "display_manager.default_display = None",
        ),
    ),
)

# Variables the inner run must not inherit from the outer environment.
# PYTEST_ADDOPTS changes its options and PYTEST_PLUGINS the order its tests run
# in; the others are dropped as a precaution.
OUTER_PYTEST_VARIABLES = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_CURRENT_TEST")
OUTER_PYTEST_PREFIXES = ("PYTEST_XDIST_",)

# Run in file order: the caplog pair first, before any PANTHER import
# installs the getLogger patch in the inner process.
INNER_TESTS = """\
import logging
import types

held = {}


def test_a_first(caplog):
    with caplog.at_level(logging.INFO):
        logging.getLogger("singleton_reset_probe.first").info("a line")
    assert caplog.messages == ["a line"]


def test_b_second(caplog):
    with caplog.at_level(logging.INFO):
        logging.getLogger("singleton_reset_probe.second").info("a line")
    assert caplog.messages == ["a line"]


def test_c_sets_state(tmp_path):
    from panther.core.observer.factory import get_observer_factory
    from panther.core.observer.impl.storage_observer import StorageObserver
    from panther.core.observer.management.event_manager import EventManager
    from panther.core.utils.log_statistics_display import display_manager

    held["factory"] = get_observer_factory()
    held["events"] = EventManager.get_instance()
    StorageObserver(
        storage_path=str(tmp_path / "storage"),
        auto_backup=False,
        log_level="WARNING",
    )
    assert StorageObserver.get_instance_count() == 1
    display_manager.displays["probe"] = types.SimpleNamespace(running=False)


def test_d_each_reset_ran():
    from panther.core.observer.factory import get_observer_factory
    from panther.core.observer.impl.storage_observer import StorageObserver
    from panther.core.observer.management.event_manager import EventManager
    from panther.core.utils.log_statistics_display import display_manager

    assert get_observer_factory() is not held["factory"]
    assert EventManager.get_instance() is not held["events"]
    assert StorageObserver.get_instance_count() == 0
    assert "probe" not in display_manager.displays
"""


def _module_file_exists(module: str) -> bool:
    """Tell whether a dotted module name resolves to a file in the repository.

    Args:
        module: The dotted module name.

    Returns:
        True when the module's ``.py`` file or package exists, without
        importing it (an import would install the getLogger patch here).
    """
    path = ROOT.joinpath(*module.split("."))
    return path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()


def _split_guard_body(
    nodes: list[ast.stmt],
) -> tuple[list[str], tuple[str, ...], tuple[str, ...]]:
    """Split one guard's body into its leading imports and the statements after.

    Args:
        nodes: The statements of one guard's body.

    Returns:
        The modules the leading import statements name (each ``import x``
        name and each ``from x import y`` module, in order), the source text
        of those import statements, and the source text of every statement
        after them.
    """
    imported = []
    imports = []
    rest = list(nodes)
    while rest and isinstance(rest[0], (ast.Import, ast.ImportFrom)):
        node = rest.pop(0)
        imports.append(ast.unparse(node))
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif node.module:
            imported.append(node.module)
    return imported, tuple(imports), tuple(ast.unparse(node) for node in rest)


def _teardown_fixture() -> ast.FunctionDef:
    """Return the conftest's ``_reset_all_singletons`` fixture as a syntax tree."""
    tree = ast.parse(CONFTEST.read_text(encoding="utf-8"))
    return next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_reset_all_singletons"
    )


def _reset_guards() -> list[tuple[str, list[str], tuple[str, ...], tuple[str, ...]]]:
    """Read the teardown's ``"<module>" in loaded`` guards from the conftest.

    Returns:
        One (guarded module, modules its body imports, its import statements,
        statements its body runs after the imports) tuple per guard.
    """
    fixture = _teardown_fixture()
    guards = []
    for node in ast.walk(fixture):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Constant)
            and isinstance(test.left.value, str)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.In)
            and isinstance(test.comparators[0], ast.Name)
            and test.comparators[0].id == "loaded"
        ):
            guards.append((test.left.value, *_split_guard_body(node.body)))
    return guards


def test_every_reset_is_guarded_by_the_module_it_imports():
    guards = _reset_guards()

    assert [guard[0] for guard in guards] == [reset[0] for reset in RESETS]
    for guard, reset in zip(guards, RESETS, strict=True):
        module, imported, imports, statements = guard
        _, expected_import, resets = reset
        assert _module_file_exists(module), module
        assert imported == [module], (module, imported)
        assert imports == (expected_import,), (module, imports)
        assert statements == resets, (module, statements)


def _targets(node: ast.stmt) -> list[ast.Name]:
    """Return the plain names an assignment statement binds.

    Args:
        node: An ``Assign``, ``AnnAssign`` or ``AugAssign`` statement.

    Returns:
        Every ``ast.Name`` among its targets.
    """
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [target for target in targets if isinstance(target, ast.Name)]


def test_every_guard_reads_the_modules_loaded_when_the_test_ends():
    fixture = _teardown_fixture()
    bindings = [
        ast.unparse(node)
        for node in ast.walk(fixture)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
        and "loaded" in {target.id for target in _targets(node)}
    ]

    # The docstring, then the yield, then the one binding of ``loaded``.
    assert [ast.unparse(node) for node in fixture.body[1:3]] == [
        "yield",
        "loaded = sys.modules",
    ]
    assert bindings == ["loaded = sys.modules"]


def _inner_environment() -> dict[str, str]:
    """Build the inner pytest run's environment from this process's own.

    Returns:
        The current environment without the outer run's pytest options,
        plugins and xdist worker variables, with ``PYTHONPATH`` set to the
        repository root and plugin auto-loading off, so no installed plugin
        reorders the inner tests (they need none).
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in OUTER_PYTEST_VARIABLES
        and not key.startswith(OUTER_PYTEST_PREFIXES)
    }
    env["PYTHONPATH"] = str(ROOT)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def test_the_teardown_leaves_caplog_working_and_still_resets(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        CONFTEST.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / "test_inner.py").write_text(INNER_TESTS, encoding="utf-8")

    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            # Plain output, so the summary line below reads the same whatever
            # FORCE_COLOR or PY_COLORS the outer environment sets.
            "--color=no",
            "-q",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=_inner_environment(),
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert re.search(r"\b4 passed\b", done.stdout), done.stdout

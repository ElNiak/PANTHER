"""The environment tutorial's examples reach neither git, the package nor a linter.

Without an output folder the tutorial's integration step writes its two examples
into ``panther/plugins/environments/integration_example`` of the checkout. git
ignores the two by name, so another file beside them is seen. The package leaves
the folder out: a name would keep the YAML file out but ship the module, which
the package search finds by its folder. flake8 reads no ``.gitignore``, and ruff
misses the rule when it starts on a folder below the root, so both are told of
the module by name. A user's own plugin lies one folder deeper, and stays visible
to git and flake8 and in the package, also under the same name.

Two cases read the linters' configuration, as the linters come with the optional
lint extra. The others copy the checkout's configuration into a small tree with
the examples and such plugins, and run the real tool there.
"""

import configparser
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

try:  # Python 3.11 and later
    import tomllib
except ModuleNotFoundError:  # Python 3.10, where pytest itself pins tomli
    import tomli as tomllib

import pytest

import panther_builder
from panther.tools.plugins.environments.tutorials.tutorial import (
    INTEGRATION_EXAMPLE_FILES,
)

REPO_ROOT = Path(panther_builder.__file__).resolve().parent

ENVIRONMENTS = "panther/plugins/environments"

EXAMPLES = sorted(
    f"{ENVIRONMENTS}/integration_example/{name}" for name in INTEGRATION_EXAMPLE_FILES
)

EXAMPLE_MODULES = [path for path in EXAMPLES if path.endswith(".py")]

#: A user's plugins: one whose name differs, and one named as the examples' folder.
USER_PLUGINS = sorted(
    [
        f"{ENVIRONMENTS}/execution_environment/my_env/my_env.py",
        f"{ENVIRONMENTS}/execution_environment/my_env/settings.yaml",
        f"{ENVIRONMENTS}/network_environment/integration_example/"
        "integration_example.py",
        f"{ENVIRONMENTS}/network_environment/integration_example/settings.yaml",
    ]
)

#: A module flake8 has one finding on: an import nothing uses.
FLAWED_MODULE = '"""Probe."""\n\nimport os\n'

#: Runs setuptools' module step, which also writes the source package's list.
BUILD_MODULES = (
    "from setuptools import setup; "
    "setup(script_args=['build_py', '--build-lib', 'built'])"
)


@pytest.fixture
def tree(tmp_path):
    """Make a small checkout: its configuration, the examples, two user plugins."""
    root = tmp_path / "checkout"
    for path in [f"{ENVIRONMENTS}/__init__.py", *EXAMPLES, *USER_PLUGINS]:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(FLAWED_MODULE if path.endswith(".py") else "")
    for name in (".gitignore", ".flake8", "MANIFEST.in", "pyproject.toml", "README.md"):
        shutil.copy(REPO_ROOT / name, root / name)
    return root


def run(root, *command):
    """Run a command in the tree, out of reach of the user's own configuration.

    A git hook that runs the tests names its own repository in ``GIT_*``
    variables, which git would follow out of the tree, so they are left out.

    Args:
        root: The tree.
        *command: The command's words.

    Returns:
        The completed process, its output as text.
    """
    kept = {
        name: value for name, value in os.environ.items() if not name.startswith("GIT_")
    }
    return subprocess.run(
        command,
        cwd=root,
        env={**kept, "HOME": str(root), "GIT_CONFIG_GLOBAL": os.devnull},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_git_ignores_the_examples_and_nothing_beside_them(tree):
    """A user's plugins and another file in the folder are listed; examples are not."""
    beside = f"{ENVIRONMENTS}/integration_example/integration_example.py"
    (tree / beside).write_text("")
    created = run(tree, "git", "init", "--quiet")
    assert created.returncode == 0, created.stderr

    listed = run(tree, "git", "ls-files", "--others", "--exclude-standard")

    assert listed.returncode == 0, listed.stderr
    assert sorted(
        path for path in listed.stdout.splitlines() if path.startswith(ENVIRONMENTS)
    ) == sorted([f"{ENVIRONMENTS}/__init__.py", beside, *USER_PLUGINS])


def test_flake8_skips_the_example_module_and_reads_a_users_plugins(tree):
    """``flake8 panther/`` reports each user module's flaw and none of the example's."""
    pytest.importorskip("flake8")

    result = run(
        tree, sys.executable, "-m", "flake8", "panther/", "--max-line-length=88"
    )

    reported = {
        Path(line.split(":")[0]).as_posix() for line in result.stdout.splitlines()
    }
    assert EXAMPLE_MODULES
    assert reported.isdisjoint(EXAMPLE_MODULES), result.stdout
    assert {path for path in USER_PLUGINS if path.endswith(".py")} <= reported, (
        result.stdout + result.stderr
    )


def test_flake8_is_told_to_skip_the_example_module():
    """``.flake8`` names the example module and nothing else."""
    config = configparser.ConfigParser()
    config.read_string((REPO_ROOT / ".flake8").read_text())

    assert config["flake8"]["extend-exclude"].split(",") == EXAMPLE_MODULES


def test_ruff_is_told_to_skip_the_example_module():
    """pyproject.toml's ruff settings name the example module and nothing else."""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())

    assert pyproject["tool"]["ruff"]["extend-exclude"] == EXAMPLE_MODULES


@pytest.mark.skipif(
    importlib.util.find_spec("setuptools") is None,
    reason="setuptools, which Python bundles up to 3.11, is not installed",
)
def test_the_package_holds_a_users_plugins_and_not_the_examples(tree):
    """The examples' folder, a subfolder included, is in neither package."""
    examples_folder = f"{ENVIRONMENTS}/integration_example/"
    (tree / examples_folder / "mine").mkdir()
    (tree / examples_folder / "mine" / "mine.py").write_text("")

    built = run(tree, sys.executable, "-c", BUILD_MODULES)
    assert built.returncode == 0, built.stderr
    [sources] = tree.glob("*.egg-info/SOURCES.txt")

    in_wheel = {
        path.relative_to(tree / "built").as_posix()
        for path in (tree / "built").rglob("*")
        if path.is_file()
    }
    in_source_package = set(sources.read_text().splitlines())

    for packaged in (in_wheel, in_source_package):
        assert set(USER_PLUGINS) <= packaged
        assert not [path for path in packaged if path.startswith(examples_folder)]

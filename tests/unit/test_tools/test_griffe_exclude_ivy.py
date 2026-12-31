"""The docs build's griffe extension prunes panther_ivy and nothing else.

The prune tests need griffe, which only the doc extra installs, and skip
without it; the test of the doc extra's floor reads pyproject.toml only, so it
runs wherever the tests do.
"""

import importlib
import sys
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

try:  # Python 3.11 and later
    import tomllib
except ModuleNotFoundError:  # Python 3.10, where pytest itself pins tomli
    import tomli as tomllib

_REPO_ROOT = Path(__file__).resolve().parents[3]

_PACKAGE = (
    ("pkg/__init__.py", ""),
    ("pkg/testers/__init__.py", ""),
    ("pkg/testers/panther_ivy/__init__.py", ""),
    ("pkg/testers/panther_ivy/api.py", "def run():\n    pass\n"),
    ("pkg/testers/other.py", "def helper():\n    pass\n"),
    ("pkg/cli.py", "from pkg.testers.panther_ivy.api import run\n"),
    # Three levels down, as in panther.plugins.services.testers.panther_ivy
    ("pkg/plugins/__init__.py", ""),
    ("pkg/plugins/services/__init__.py", ""),
    ("pkg/plugins/services/testers/__init__.py", ""),
    ("pkg/plugins/services/testers/panther_ivy/__init__.py", ""),
    # Under a parent not named testers
    ("pkg/tools/__init__.py", ""),
    ("pkg/tools/panther_ivy.py", ""),
)


@pytest.fixture
def griffe():
    """The griffe package, or a skip where the doc extra is not installed."""
    return pytest.importorskip("griffe")


def _load(griffe, tmp_path):
    """Load the sample package the way the docs build does."""
    for relative, text in _PACKAGE:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    griffe_exclude_ivy = importlib.import_module(
        "panther.tools.docs_gen.mkdocs.griffe_exclude_ivy"
    )
    extension_file = Path(griffe_exclude_ivy.__file__)
    try:
        extensions = griffe.load_extensions(f"{extension_file}:ExcludeIvyExtension")
    finally:
        # griffe loads an extension file as a top-level module named after the file.
        sys.modules.pop(extension_file.stem, None)
    loader = griffe.GriffeLoader(
        extensions=extensions,
        search_paths=[str(tmp_path)],
        allow_inspection=False,
    )
    pkg = loader.load("pkg", try_relative_path=False, find_stubs_package=True)
    loader.resolve_aliases(implicit=False, external=None)
    return pkg


def _modules(griffe, module):
    """Yield a module and every module below it."""
    yield module
    for member in module.members.values():
        if isinstance(member, griffe.Module):
            yield from _modules(griffe, member)


def test_panther_ivy_leaves_the_loaded_package(griffe, tmp_path):
    """Once griffe has loaded the package, no panther_ivy member is left in it.

    The sample holds panther_ivy at three places: one level down, three levels
    down and under a parent not named ``testers``.
    """
    pkg = _load(griffe, tmp_path)

    assert [m.path for m in _modules(griffe, pkg) if "panther_ivy" in m.members] == []


def test_the_prune_keeps_siblings_and_importers(griffe, tmp_path):
    """A sibling module and an importing module's alias both survive the prune."""
    pkg = _load(griffe, tmp_path)

    assert "other" in pkg["testers"].members
    assert pkg["cli"].members["run"].is_alias


def test_the_doc_extra_brings_the_griffe_that_fires_on_package():
    """The doc extra installs a mkdocstrings-python that requires griffe 2.

    griffe 2 fires ``on_package``, the hook the extension prunes in; griffe 1.13
    and older fire only ``on_package_loaded``, so under them nothing would be
    pruned. mkdocstrings-python 2.0.3 is the first release that requires
    griffe 2, so the extra admits it and none of the releases before it, for
    every interpreter (no environment marker), however the name is spelled.
    """
    with (_REPO_ROOT / "pyproject.toml").open("rb") as handle:
        extras = tomllib.load(handle)["project"]["optional-dependencies"]
    requirements = [
        r
        for r in (Requirement(entry) for entry in extras["doc"])
        if canonicalize_name(r.name) == "mkdocstrings-python"
    ]

    assert len(requirements) == 1
    (requirement,) = requirements
    assert requirement.marker is None
    # A 1.x version, the 2.0 versions below the floor, and the floor itself.
    versions = ["1.19.0", "2.0.0", "2.0.1", "2.0.2", "2.0.3"]
    assert list(requirement.specifier.filter(versions)) == ["2.0.3"]

"""Where plugin creation finds its templates and tutorials, and what ships them.

The templates and the tutorial scripts live beside ``plugin_creator`` under
``panther/tools/plugins/<type>s/tutorials/``, in a checkout and in an installed
package alike, so the lookup must find them there whatever mode PANTHER
detects. Installed mode is simulated by making ``is_development_mode`` report
False.

An installed package has the template files only if package-data names them,
so the next tests read ``pyproject.toml`` and apply setuptools' own matching
rule (a recursive glob under ``panther/``, files only) to the template tree.

An installed template folder also holds the byte-code pip compiled from it;
the last tests show that neither a new plugin nor a new subplugin gets any of
it.
"""

import glob
import os
import shutil
import sys
from pathlib import Path

import pytest

from panther.tools.plugins import plugin_creator

try:  # Python 3.11 and later
    import tomllib
except ModuleNotFoundError:  # Python 3.10, where pytest itself pins tomli
    import tomli as tomllib

_PACKAGE_DIR = Path(plugin_creator.__file__).resolve().parents[2]
_PYPROJECT = _PACKAGE_DIR.parent / "pyproject.toml"
_TUTORIALS = {
    "service": "services",
    "environment": "environments",
    "protocol": "protocols",
}


@pytest.fixture
def installed_mode(monkeypatch):
    """Make PANTHER report that it runs from an installed package."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)


@pytest.mark.parametrize("plugin_type", sorted(_TUTORIALS))
def test_installed_mode_finds_the_template_directory(installed_mode, plugin_type):
    """The template directory is the one beside ``plugin_creator``."""
    expected = (
        Path(plugin_creator.__file__).parent
        / _TUTORIALS[plugin_type]
        / "tutorials"
        / "template"
    )

    found = plugin_creator.get_template_directory(plugin_type)

    assert Path(found) == expected
    assert expected.is_dir()


@pytest.mark.parametrize("plugin_type", sorted(_TUTORIALS))
def test_installed_mode_launches_the_tutorial_script(
    installed_mode, monkeypatch, plugin_type
):
    """The tutorial runs as a child Python on the script beside ``plugin_creator``."""
    calls = []
    monkeypatch.setattr(
        plugin_creator.subprocess, "call", lambda args: calls.append(args) or 0
    )
    script = (
        Path(plugin_creator.__file__).parent
        / _TUTORIALS[plugin_type]
        / "tutorials"
        / "tutorial.py"
    )

    status = plugin_creator.run_tutorial(plugin_type)

    assert status == 0
    assert calls == [[sys.executable, str(script)]]


def _package_data_patterns():
    """Return the ``panther`` package-data patterns from ``pyproject.toml``."""
    config = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    return config["tool"]["setuptools"]["package-data"]["panther"]


def _files_matching(pattern):
    """Return the files under ``panther/`` a package-data pattern selects.

    Args:
        pattern: A package-data pattern, relative to ``panther/``.

    Returns:
        The matched files, as paths relative to ``panther/``.
    """
    hits = glob.glob(str(_PACKAGE_DIR / pattern), recursive=True)
    return {
        Path(hit).relative_to(_PACKAGE_DIR).as_posix()
        for hit in hits
        if os.path.isfile(hit)
    }


def test_package_data_ships_every_template_file():
    """Each file of every plugin type's template tree matches a pattern.

    Dot-named files (a ``.DS_Store``, an editor's swap file) are left out:
    setuptools' glob never matches them, and none is a template.
    """
    templates = {
        relative.as_posix()
        for path in _PACKAGE_DIR.glob("tools/plugins/*/tutorials/template/**/*")
        if path.is_file()
        for relative in [path.relative_to(_PACKAGE_DIR)]
        if "__pycache__" not in relative.parts
        and not any(part.startswith(".") for part in relative.parts)
    }
    matched = set()
    for pattern in _package_data_patterns():
        matched |= _files_matching(pattern)

    assert templates
    assert sorted(templates - matched) == []


def test_every_tutorial_pattern_matches_a_file():
    """No package-data pattern for the tutorials names a folder that does not exist."""
    tutorial_patterns = [p for p in _package_data_patterns() if "tutorials" in p]

    assert tutorial_patterns
    assert [p for p in tutorial_patterns if not _files_matching(p)] == []


def test_create_plugin_copies_no_byte_code(tmp_path, monkeypatch):
    """A template's ``__pycache__`` folders and ``.pyc`` files stay behind.

    The template is a copy of the environment template, with byte-code at its
    top level and inside a folder that is copied whole; the folder's other
    file still arrives.
    """
    template = tmp_path / "template"
    shutil.copytree(
        plugin_creator.get_template_directory("environment"),
        template,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (template / "__pycache__").mkdir()
    (template / "__pycache__" / "x.cpython-310.pyc").write_bytes(b"\0")
    (template / "stray.pyc").write_bytes(b"\0")
    (template / "extra" / "__pycache__").mkdir(parents=True)
    (template / "extra" / "__pycache__" / "y.cpython-310.pyc").write_bytes(b"\0")
    (template / "extra" / "notes.txt").write_text("kept\n")
    monkeypatch.setattr(
        plugin_creator, "get_template_directory", lambda plugin_type: template
    )
    out = tmp_path / "out"

    created = plugin_creator.create_plugin(
        "environment", "probeenv", output_dir=str(out)
    )

    names = sorted(path.relative_to(out).as_posix() for path in out.rglob("*"))
    assert created is True
    assert "probeenv/probeenv.py" in names
    assert "probeenv/extra/notes.txt" in names
    assert [n for n in names if "__pycache__" in n or n.endswith(".pyc")] == []


def test_create_subplugin_copies_no_byte_code(tmp_path, monkeypatch, capsys):
    """A subplugin gets the template's files but not its ``.pyc`` files.

    The template folder has no folder for the subplugin type, so its top-level
    files are the ones copied; one of them is stray byte-code.
    """
    template = tmp_path / "template"
    (template / "__pycache__").mkdir(parents=True)
    (template / "__pycache__" / "thing.cpython-310.pyc").write_bytes(b"\0")
    (template / "stray.pyc").write_bytes(b"\0")
    (template / "thing.py").write_text("x = 1\n")
    monkeypatch.setattr(
        plugin_creator, "get_template_directory", lambda plugin_type: template
    )
    plugins = tmp_path / "plugins"
    (plugins / "probeplug").mkdir(parents=True)

    created = plugin_creator.create_subplugin(
        "service", "probeplug", "iut", output_dir=str(plugins)
    )

    names = sorted(path.relative_to(plugins).as_posix() for path in plugins.rglob("*"))
    assert created is True, capsys.readouterr().out
    assert names == [
        "probeplug",
        "probeplug/iut",
        "probeplug/iut/__init__.py",
        "probeplug/iut/thing.py",
    ]

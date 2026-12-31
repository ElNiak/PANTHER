"""Every folder the docs build writes reference pages for is a regular package."""

from pathlib import Path

_PANTHER = Path(__file__).resolve().parents[3] / "panther"


def test_every_documented_module_folder_has_an_init():
    """Each folder on the way from panther/ to a documented module has ``__init__.py``.

    The reference-page generator writes a page for each module under panther/,
    and mkdocstrings collects a module only when each folder on the way has an
    ``__init__.py``: without one, the docs build aborts on that module's page.

    Two kinds of file are left out, because the generator writes no page for
    them. One is ``__main__.py``. The other is every file of panther_ivy: it is
    a separate git submodule, documented in its own repository, and its folders
    of scripts need not be packages.

    The walk reads the disk, not git's index, because the generator does too:
    an untracked file in a folder without ``__init__.py`` aborts a local docs
    build in the same way.
    """
    folders = {
        folder
        for path in _PANTHER.rglob("*.py")
        if path.name != "__main__.py"
        and "panther_ivy" not in path.relative_to(_PANTHER).parts
        for folder in path.parents
        if folder.is_relative_to(_PANTHER)
    }
    assert folders, f"no documented module found under {_PANTHER}"

    missing = sorted(
        folder.relative_to(_PANTHER.parent).as_posix()
        for folder in folders
        if not (folder / "__init__.py").is_file()
    )

    assert missing == []

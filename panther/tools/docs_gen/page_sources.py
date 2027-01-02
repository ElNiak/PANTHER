"""Which tracked file each documentation page is made from.

The documentation build copies, converts and generates its pages, so the place
of a page in the site says nothing about the file a reader would have to edit.
"""

from pathlib import Path

#: Each Markdown file that the build copies to the top of the site, with the
#: name of its page.
TOP_PAGES = {
    "INSTALL.md": "INSTALL.md",
    "QUICK_START.md": "QUICK_START.md",
    "workflow.md": "workflow.md",
    "panther/plugins/plugins_inventory.md": "plugins_inventory.md",
    "CONTRIBUTING.md": "contributing.md",
    "CHANGELOG.md": "changelog.md",
    "LICENSE.md": "license.md",
}

#: Each explanation page with the package whose docstring it shows.
EXPLANATION_PAGES = {
    "explanation/plugin_system.md": "panther/plugins/__init__.py",
    "explanation/config_system.md": "panther/config/__init__.py",
    "explanation/events.md": "panther/core/__init__.py",
}

#: Pages written by a script from many files, so without one source to edit.
_GENERATED_PAGES = frozenset({"plugins_inventory.md", "reference/config_schema.md"})

#: The folder of the code reference, which holds one page for each module.
_CODE_REFERENCE = "panther/panther/"


def source_of_page(page: str, root: Path) -> str | None:
    """Find the file a reader edits to change a page.

    Args:
        page: The page's path below the generated docs directory, with ``/``.
        root: The checkout's directory.

    Returns:
        The source's path relative to ``root``, with ``/``; None for a page
        without one source in this repository, such as a generated one or a
        page of the panther_ivy submodule.
    """
    if page in _GENERATED_PAGES or "/panther_ivy/" in page:
        return None
    if page in EXPLANATION_PAGES:
        return EXPLANATION_PAGES[page]
    candidates = [source for source, name in TOP_PAGES.items() if name == page]
    candidates.append(f"docs_src/{page}")
    if page.startswith(_CODE_REFERENCE):
        module = page[len("panther/") : -len(".md")]
        candidates.append(f"{module}.py")
        if module.endswith("/index"):
            candidates.append(f"{module[: -len('index')]}__init__.py")
    elif page.startswith("panther/"):
        candidates.append(page)
    return next((c for c in candidates if (root / c).is_file()), None)


def page_of_package(init_file: str, root: Path) -> str | None:
    """Find the page that shows a package's docstring.

    Args:
        init_file: The package's ``__init__.py``, relative to ``root``.
        root: The checkout's directory.

    Returns:
        str | None: The page's path below the generated docs directory: the explanation
        page if the package has one, otherwise its page in the code reference; None for
        a file that has neither.
    """
    for page, source in EXPLANATION_PAGES.items():
        if source == init_file:
            return page
    page = f"panther/{init_file[: -len('__init__.py')]}index.md"
    return page if source_of_page(page, root) == init_file else None

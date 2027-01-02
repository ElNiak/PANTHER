"""Each documentation page names the tracked file a reader edits to change it."""

from pathlib import Path

import pytest
import yaml

from panther.tools.docs_gen.link_rewriting import rewrite_links_flat
from panther.tools.docs_gen.page_sources import (
    EXPLANATION_PAGES,
    TOP_PAGES,
    source_of_page,
)
from panther.tools.docs_gen.previous_site import (
    NEW_PAGE_OF_PAGE,
    PACKAGE_OF_PAGE,
    PAGES_BELOW_PACKAGE,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


class _NamingLoader(yaml.SafeLoader):
    """A ``SafeLoader`` that reads each unknown tag as its own name."""


_NamingLoader.add_multi_constructor("", lambda loader, suffix, node: suffix)


def _mkdocs_config() -> dict:
    """Read mkdocs.yml without importing what its Python tags name.

    Returns:
        The configuration, each Python tag as text.
    """
    text = (REPO_ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    return yaml.load(text, Loader=_NamingLoader)


@pytest.mark.parametrize(
    ("page", "source"),
    [
        ("index.md", "docs_src/index.md"),
        ("contributing.md", "CONTRIBUTING.md"),
        ("how-to/configuration.md", "docs_src/how-to/configuration.md"),
        ("explanation/events.md", "panther/core/__init__.py"),
        ("panther/webapp/USER_GUIDE.md", "panther/webapp/USER_GUIDE.md"),
        ("panther/panther/index.md", "panther/__init__.py"),
        ("panther/panther/cli/index.md", "panther/cli/__init__.py"),
        ("panther/panther/cli/commands/docs.md", "panther/cli/commands/docs.py"),
        ("plugins_inventory.md", None),
        ("reference/config_schema.md", None),
        ("panther/plugins/services/testers/panther_ivy/README.md", None),
        ("no/such/page.md", None),
    ],
)
def test_a_page_leads_to_its_source_or_to_none(page, source):
    """A copied, a generated and an unknown page each give the right answer."""
    assert source_of_page(page, REPO_ROOT) == source


def test_every_named_source_is_a_relative_path_to_a_file():
    """A path of the build computer would be a dead address on the site."""
    pages = [*TOP_PAGES.values(), *EXPLANATION_PAGES]
    docs_src = REPO_ROOT / "docs_src"
    pages += [p.relative_to(docs_src).as_posix() for p in docs_src.rglob("*.md")]
    for page in pages:
        source = source_of_page(page, REPO_ROOT)
        if source is None:
            assert page in ("plugins_inventory.md", "reference/config_schema.md")
            continue
        assert not Path(source).is_absolute(), source
        assert (REPO_ROOT / source).is_file(), source


def test_a_link_to_a_package_leads_to_its_page():
    """On GitHub it opens the docstring's file; the site has that text as a page."""
    text = (
        "[a](panther/plugins/__init__.py) [b](panther/cli/__init__.py) "
        "[c](panther/no_such/__init__.py) [d](panther/cli/commands/docs.py)"
    )

    assert rewrite_links_flat(text, "CONTRIBUTING.md", TOP_PAGES, REPO_ROOT) == (
        "[a](explanation/plugin_system.md) [b](panther/panther/cli/index.md) c d"
    )


def test_every_address_of_the_previous_site_leads_to_a_page():
    """The build skips an address whose new page is gone, so a rename shows here."""
    packages = {*PACKAGE_OF_PAGE.values(), *PAGES_BELOW_PACKAGE}
    gone = [
        package
        for package in packages
        if not (REPO_ROOT / "panther" / package / "__init__.py").is_file()
    ]
    # The build writes two pages and takes one from the panther_ivy submodule
    made_by_the_build = {
        "plugins_inventory.md",
        "reference/ivy_models.md",
        "panther/plugins/services/testers/panther_ivy/README.md",
    }
    gone += [
        page
        for page in {*NEW_PAGE_OF_PAGE.values()} - made_by_the_build
        if source_of_page(page, REPO_ROOT) is None
    ]

    assert gone == []


def test_the_edit_address_starts_at_the_root_of_the_main_branch():
    """The sources are relative to the repository, and no script runs after."""
    config = _mkdocs_config()
    gen_files = next(
        p["gen-files"]
        for p in config["plugins"]
        if "gen-files" in p and p != "gen-files"
    )

    assert config["edit_uri"] == "edit/production/"
    assert gen_files["scripts"][-1].endswith("/gen_edit_paths.py")


def test_nothing_empties_the_menu_of_the_code_reference():
    """navigation.indexes works neither with toc.integrate nor with section-index.

    With either of them, a package's page has an empty menu and an empty list of
    contents, and mkdocs gives no warning.
    """
    config = _mkdocs_config()
    plugins = [p if isinstance(p, str) else next(iter(p)) for p in config["plugins"]]

    assert "navigation.indexes" in config["theme"]["features"]
    assert "toc.integrate" not in config["theme"]["features"]
    assert "literate-nav" in plugins
    assert "section-index" not in plugins


def test_the_icons_come_from_the_theme():
    """The index of pymdownx knows no ``:material-...:`` or ``:octicons-...:``."""
    emoji = next(
        e["pymdownx.emoji"]
        for e in _mkdocs_config()["markdown_extensions"]
        if isinstance(e, dict) and "pymdownx.emoji" in e
    )

    assert emoji == {
        "emoji_index": "tag:yaml.org,2002:python/name:material.extensions.emoji.twemoji",
        "emoji_generator": (
            "tag:yaml.org,2002:python/name:material.extensions.emoji.to_svg"
        ),
    }

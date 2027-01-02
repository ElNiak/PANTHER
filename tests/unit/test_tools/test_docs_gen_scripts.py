"""The scripts that mkdocs runs to add pages give each page its right address.

A dead edit button, a redirect to nowhere and a doubled link stop no build, not
even a strict one. The scripts run here with a stand-in for the
``mkdocs_gen_files`` module, which only the doc extra installs.
"""

import io
import re
import runpy
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from panther.tools.docs_gen.generate_plugin_inventory import generate_plugin_inventory
from panther.tools.docs_gen.link_rewriting import rewrite_links_flat
from panther.tools.docs_gen.page_sources import TOP_PAGES, source_of_page

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS = REPO_ROOT / "panther" / "tools" / "docs_gen" / "mkdocs"
_IVY_TREE = "panther/plugins/services/testers/panther_ivy"


class _Files(list):
    """The site's files as mkdocs gives them, from their paths."""

    def __init__(self, paths: list[str]):
        super().__init__(
            SimpleNamespace(
                src_uri=path,
                dest_uri=re.sub(r"\.md$", ".html", path),
                is_documentation_page=lambda path=path: path.endswith(".md"),
            )
            for path in paths
        )

    def get_file_from_path(self, path: str):
        """Return the file with this source path, or None."""
        return next((file for file in self if file.src_uri == path), None)


@pytest.fixture
def run_script(monkeypatch):
    """Return a function that runs one script for a site with the given files."""

    def run(name: str, root: Path, paths: list[str]) -> tuple[dict, dict]:
        """Run a script.

        Args:
            name: The script's file name.
            root: The directory it runs in.
            paths: The paths of the site's files.

        Returns:
            The text of each file it wrote, and each edit address it set.
        """
        written, edit_paths = {}, {}

        @contextmanager
        def open_file(path, mode):
            with io.StringIO() as file:
                yield file
                written[path] = file.getvalue()

        editor = SimpleNamespace(
            files=_Files(paths), set_edit_path=edit_paths.__setitem__
        )
        stand_in = SimpleNamespace(
            FilesEditor=SimpleNamespace(current=lambda: editor),
            config=SimpleNamespace(site_url="https://x.org/site/"),
            open=open_file,
        )
        monkeypatch.setitem(sys.modules, "mkdocs_gen_files", stand_in)
        monkeypatch.chdir(root)
        runpy.run_path(str(_SCRIPTS / name))
        return written, edit_paths

    return run


def test_every_page_gets_its_source_as_edit_address(run_script):
    """The address is joined to edit_uri, so it is relative to the repository."""
    paths = [
        "index.md",
        "panther/panther/cli/index.md",
        "plugins_inventory.md",
        "a.css",
    ]

    _, edit_paths = run_script("gen_edit_paths.py", REPO_ROOT, paths)

    assert edit_paths == {
        "index.md": "docs_src/index.md",
        "panther/panther/cli/index.md": "panther/cli/__init__.py",
        "plugins_inventory.md": None,
    }


def test_an_old_address_leads_to_the_new_page(run_script, tmp_path):
    """Each target is relative to its old address; one that is a page has none.

    ``config`` and ``panther/config/api_reference`` are both at once here.
    """
    new = {
        "config_core.html": "panther/panther/config/core/index.html",
        "panther/config/core/index.html": "../../panther/config/core/index.html",
        "panther/SUMMARY.html": "panther/index.html",
        "panther/index.html": "panther/index.html",
        "panther_overview.html": "panther/panther/index.html",
        "panther/config/DEVELOPER_GUIDE.html": "../panther/config/index.html",
        "panther/config/tutorial/quickstart.html": "../../../how-to/configuration.html",
        "panther/plugins/plugins_inventory.html": "../../plugins_inventory.html",
        "tester_panther_ivy.html": f"{_IVY_TREE}/README.html",
    }
    paths = [
        "config.md",
        "how-to/configuration.md",
        "panther/SUMMARY.md",
        "panther/config/api_reference.md",
        "panther/panther/index.md",
        "panther/panther/config/index.md",
        "panther/panther/config/core/index.md",
        "plugins_inventory.md",
        f"{_IVY_TREE}/README.md",
    ]

    written, _ = run_script("gen_redirects.py", tmp_path, paths)

    targets = {
        old: re.search(r'content="0; url=([^"]+)"', page)[1]
        for old, page in written.items()
    }
    assert targets == new | {
        "panther/config/index.html": "../panther/config/index.html"
    }
    assert (
        '<link rel="canonical" href="https://x.org/site/plugins_inventory.html">'
        in written["panther/plugins/plugins_inventory.html"]
    )


def test_a_model_whose_source_is_published_is_listed_once(run_script, tmp_path):
    """The build puts some .ivy files beside their pages; only the page is listed."""
    folder = f"{_IVY_TREE}/doc/examples"
    (tmp_path / folder).mkdir(parents=True)
    (tmp_path / folder / "a.ivy").write_text("#lang ivy1.7\n")

    written, _ = run_script(
        "gen_ivy_models.py", tmp_path, [f"{folder}/a.ivy", f"{folder}/a.md"]
    )

    page = written["reference/ivy_models.md"]
    assert page.endswith(f"\n## doc/examples\n\n[a](../{folder}/a.md)\n")


def test_every_name_in_the_plugin_inventory_leads_to_a_page(monkeypatch, capsys):
    """The link opens a file on GitHub and that file's page on the site."""
    monkeypatch.chdir(REPO_ROOT)
    source = "panther/plugins/plugins_inventory.md"

    generate_plugin_inventory("panther/plugins", "markdown")

    inventory = capsys.readouterr().out
    names = re.findall(r"^\| \[([^\]]+)\]\(([^)]+)\) \|", inventory, re.MULTILINE)
    rows = [line for line in inventory.splitlines() if line.startswith("| ")]
    assert len(names) == len([r for r in rows if not r.startswith("| Plugin |")]) > 10
    assert [
        n for n in names if not (REPO_ROOT / source).parent.joinpath(n[1]).is_file()
    ] == []
    published = rewrite_links_flat(inventory, source, TOP_PAGES, REPO_ROOT)
    pages = re.findall(r"^\| \[[^\]]+\]\(([^)]+)\) \|", published, re.MULTILINE)
    assert len(pages) == len(names)
    lost = [p for p in pages if _IVY_TREE not in p and not source_of_page(p, REPO_ROOT)]
    assert lost == []

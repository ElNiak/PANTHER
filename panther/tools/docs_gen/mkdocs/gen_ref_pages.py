# https://mkdocstrings.github.io/recipes/#automatic-code-reference-pages

"""Generate the code reference pages and navigation."""

import logging
from pathlib import Path

import mkdocs_gen_files
from mkdocs.structure.files import InclusionLevel

from panther.tools.docs_gen.link_rewriting import read_md_as_utf8
from panther.tools.docs_gen.page_sources import TOP_PAGES

# mkdocs shows what is logged under its own name, and counts the warnings
log = logging.getLogger("mkdocs.plugins.gen_ref_pages")

nav = mkdocs_gen_files.Nav()

# Use cwd (mkdocs always runs from the project root where mkdocs.yml lives).
# Do NOT use Path(__file__).resolve() — that follows symlinks into
# site-packages when the package is installed non-editable.
root = Path.cwd()
srcs = [root / "panther"]

print(f"Generating reference pages in {root}")
print(f"Source directories: {srcs}")

# First process Python files
for src in srcs:
    print(f"Generating reference pages for Python files in {src}")
    for path in sorted(src.rglob("*.py")):
        # Include all files except those in panther_ivy directory (with specific
        # exceptions)
        # This is more readable with explicit exclude/include logic
        if "/panther_ivy/" in path.as_posix():
            # Skip the panther_ivy submodule: documented in its own repository
            continue

        module_path = (
            path.relative_to(root).with_suffix("").as_posix().replace("/", ".")
        )
        doc_path = path.relative_to(root).with_suffix(".md")
        full_doc_path = Path("panther", doc_path)
        print(f"  {module_path} -> {doc_path}")

        parts = tuple(module_path.split("."))

        if parts[-1] == "__init__":
            parts = parts[:-1]
            doc_path = doc_path.with_name("index.md")
            full_doc_path = full_doc_path.with_name("index.md")
        elif parts[-1] == "__main__":
            continue

        print(f"  Module: {parts} -> {doc_path}")
        nav[parts] = doc_path.as_posix()

        with mkdocs_gen_files.open(full_doc_path, "w") as fd:
            ident = ".".join(parts)
            # The whole name tells the many config_schema and events pages apart
            # in browser tabs; without one, a package's page is called "Index"
            fd.write(f"---\ntitle: {ident}\n")
            # The guides come first in a search for a word that both have
            fd.write("search:\n  boost: 0.5\n---\n\n")
            fd.write(f"::: {ident}\n")
            if path.name == "__init__.py":
                # A package shows again what its modules hold. Without the
                # inherited members, which each module's page has, the page of
                # the events package is half as large.
                fd.write("    options:\n      inherited_members: false\n")

# Then give each Markdown file in the source directories a page and a nav entry.
# `panther docs build` has already copied these files, links rewritten, to the
# same place under docs_dir (panther/<path>, beside SUMMARY.md); a copy already
# there is kept, and only a plain `mkdocs build` gets the file written here.
# Root-level Markdown is not read: the build copies it and mkdocs.yml's nav
# lists it. The key keeps the ".md" suffix, so it never collides with a module.
docs_dir = Path(mkdocs_gen_files.config.docs_dir)


def warn_of_fallback(path: Path):
    """Name a Markdown file that was not read as UTF-8.

    Args:
        path: The file.
    """
    log.warning(
        "%s is not valid UTF-8 and is read as Windows-1252; check its page for "
        "wrong characters, or save the file as UTF-8",
        path.relative_to(root).as_posix(),
    )


for src in srcs:
    print(f"Generating pages for Markdown files in {src}")
    for path in sorted(src.rglob("*.md")):
        if "/panther_ivy/" in path.as_posix():
            # Skip the panther_ivy submodule: documented in its own repository
            continue
        relative_path = path.relative_to(src)
        if {"submodules", "template"} & set(relative_path.parts):
            continue  # Jinja templates and vendored trees, as the build skips them
        page = Path(src.name, relative_path)
        if page.as_posix() in TOP_PAGES:
            continue  # mkdocs.yml's nav lists its page, at the top of the site
        nav[(src.name, *relative_path.parts)] = relative_path.as_posix()
        print(f"  Markdown: {relative_path.as_posix()} -> {page.as_posix()}")

        if not (docs_dir / page).exists():
            with mkdocs_gen_files.open(page, "w") as fd:
                fd.write(read_md_as_utf8(path, warn_of_fallback))

with mkdocs_gen_files.open("panther/SUMMARY.md", "w") as nav_file:
    nav_lit = nav.build_literate_nav()
    print(nav_lit)
    nav_file.writelines(nav_lit)
    print("Navigation file written to panther/SUMMARY.md")

# The menu is made from this list; as a page it would turn up in the search.
# exclude_docs in mkdocs.yml comes too late, after literate-nav has read it.
nav_page = mkdocs_gen_files.FilesEditor.current().files.get_file_from_path(
    "panther/SUMMARY.md"
)
nav_page.inclusion = InclusionLevel.EXCLUDED

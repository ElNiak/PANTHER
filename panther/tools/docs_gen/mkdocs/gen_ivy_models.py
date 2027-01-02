"""List the pages made from the Ivy sources of the panther_ivy submodule.

The site has one page for each .ivy file. They are too many for the menu and
are left out of the search, whose first results they would otherwise fill, so
this page is the way to them.
"""

from collections import defaultdict
from pathlib import Path
from urllib.parse import quote

import mkdocs_gen_files

IVY_TREE = Path("panther", "plugins", "services", "testers", "panther_ivy")
PAGE = "reference/ivy_models.md"

pages_by_folder = defaultdict(list)
for file in mkdocs_gen_files.FilesEditor.current().files:
    if not file.is_documentation_page():
        continue  # Such as an .ivy source that the build published beside its page
    page = Path(file.src_uri)
    if page.is_relative_to(IVY_TREE) and page.with_suffix(".ivy").is_file():
        pages_by_folder[page.parent.relative_to(IVY_TREE).as_posix()].append(page)

with mkdocs_gen_files.open(PAGE, "w") as f:
    f.write(
        "# Ivy Models and Libraries\n\n"
        "Each name opens the text and the code of one `.ivy` file of the "
        f"[Ivy tester](../{IVY_TREE.as_posix()}/README.md), under its folder there. "
        "The search does not cover these pages: use your browser's search on this "
        "one. The models of the protocols are below `protocol-testing/`, the "
        "examples of the Ivy manual below `doc/examples/`.\n"
    )
    for folder in sorted(pages_by_folder):
        links = [
            f"[{page.stem}](../{quote(page.as_posix())})"
            for page in sorted(pages_by_folder[folder])
        ]
        f.write(f"\n## {folder.strip()}\n\n" + " · ".join(links) + "\n")

"""Generate Diataxis explanation pages from module docstrings.

Registered as a gen-files hook in mkdocs.yml alongside gen_ref_pages.py.
Each explanation page extracts the module docstring at build time and writes
it as markdown, each of its sections under a heading — no mkdocstrings
directive — so that autorefs only
registers identifiers from the Code Reference pages (gen_ref_pages.py).
"""

import ast
from pathlib import Path

import mkdocs_gen_files

from panther.tools.docs_gen.docstring_markdown import docstring_to_page
from panther.tools.docs_gen.page_sources import EXPLANATION_PAGES

root = Path.cwd()

for doc_path, source_file in EXPLANATION_PAGES.items():
    src = root / source_file
    if not src.exists():
        continue
    tree = ast.parse(src.read_text(encoding="utf-8"))
    docstring = ast.get_docstring(tree) or ""
    module_name = source_file.replace("/__init__.py", "").replace("/", ".")
    ref_path = source_file.replace("/__init__.py", "/index.md")
    with mkdocs_gen_files.open(doc_path, "w") as f:
        f.write(docstring_to_page(docstring) + "\n")
        f.write(f"\n---\n\n")
        f.write(f"*Full API reference: [{module_name}](../panther/{ref_path})*\n")

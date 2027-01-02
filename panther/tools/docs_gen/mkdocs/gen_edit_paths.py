"""Point the edit button of every page at the page's source in the repository.

Registered last among the gen-files scripts in mkdocs.yml, so that it sees the
pages the others write. MkDocs itself would join each page's place in the site
to ``edit_uri``, where no such file exists. A path set here is relative to
``edit_uri``, which names the root of the repository; None leaves the button out.
"""

from pathlib import Path

import mkdocs_gen_files

from panther.tools.docs_gen.page_sources import source_of_page

root = Path.cwd()
editor = mkdocs_gen_files.FilesEditor.current()

for file in editor.files:
    if file.is_documentation_page():
        editor.set_edit_path(file.src_uri, source_of_page(file.src_uri, root))

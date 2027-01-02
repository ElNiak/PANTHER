"""Lead the addresses of the previous site to the pages that took their place.

Papers, bookmarks and search engines hold them. The previous site had a page
for each README, most of them at the top of the site; what they said is now in
the docstring of the package, whose page is in the code reference. An address
that is not listed here gets the site's 404 page, which names where to look.
"""

import html
import posixpath

import mkdocs_gen_files

from panther.tools.docs_gen.previous_site import (
    NEW_PAGE_OF_PAGE,
    PACKAGE_OF_PAGE,
    PAGES_BELOW_PACKAGE,
)

_MOVED = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Moved</title>
<link rel="canonical" href="{canonical}">
<meta name="robots" content="noindex">
<meta http-equiv="refresh" content="0; url={target}">
</head>
<body><p>This page has moved <a href="{target}">here</a>.</p></body>
</html>
"""

_CODE_REFERENCE = "panther/panther"

files = mkdocs_gen_files.FilesEditor.current().files
packages = {
    posixpath.dirname(file.src_uri)[len(_CODE_REFERENCE) :].strip("/")
    for file in files
    if file.src_uri.startswith(f"{_CODE_REFERENCE}/")
    and file.src_uri.endswith("/index.md")
}

moved = {f"{page}.html": package for page, package in PACKAGE_OF_PAGE.items()}
# Its README's page, at the place the package has below panther/
moved |= {posixpath.join("panther", p, "index.html"): p for p in packages}
moved |= {
    posixpath.join("panther", package, f"{page}.html"): package
    for package, pages in PAGES_BELOW_PACKAGE.items()
    for page in pages
}
new_pages = {
    old: posixpath.join(_CODE_REFERENCE, package, "index.md")
    for old, package in moved.items()
    if package in packages
}
new_pages |= {f"{old}.html": page for old, page in NEW_PAGE_OF_PAGE.items()}

# SUMMARY.md holds the menu of the code reference and is not published
taken = {file.dest_uri for file in files if file.src_uri != "panther/SUMMARY.md"}
for old, page in sorted(new_pages.items()):
    new_page = files.get_file_from_path(page)
    if old in taken or new_page is None:
        continue
    target = posixpath.relpath(new_page.dest_uri, posixpath.dirname(old) or ".")
    canonical = posixpath.join(
        mkdocs_gen_files.config.site_url or "", new_page.dest_uri
    )
    with mkdocs_gen_files.open(old, "w") as f:
        f.write(
            _MOVED.format(target=html.escape(target), canonical=html.escape(canonical))
        )

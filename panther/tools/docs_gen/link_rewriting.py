"""Link-rewriting helpers for documentation copies.

Provides functions to rewrite markdown links during documentation builds,
handling flat copies, hierarchy copies, non-doc link stripping, and
Ivy-to-Markdown conversion.
"""

import html
import re
from pathlib import Path
from typing import Callable, Optional

from panther.tools.docs_gen.page_sources import page_of_package

_MD_LINK_RE = re.compile(r"(!?\[([^\]]*)\])\(([^)]+)\)")
_MD_REF_LINK_RE = re.compile(r"^(\s*\[([^\]]+)\]:\s+)(\S+)", re.MULTILINE)
# "[key]: target" alone on its line, with the line's end; not a footnote's text
_LINK_DEFINITION_RE = re.compile(
    r"^ {0,3}\[(?!\^)([^\]\n]+)\]:[ \t]+(\S+)[ \t]*(?:\n|\Z)", re.MULTILINE
)
_LINK_BY_KEY_RE = re.compile(r"(?<!\\)\[([^\[\]]+)\]\[([^\[\]\n]*)\]")
_NON_DOC_EXTS = frozenset(
    {
        ".html",
        ".py",
        ".sh",
        ".txt",
        ".pdf",
        ".yml",
        ".yaml",
        ".json",
        ".toml",
        ".cfg",
        ".ini",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".svg",
        ".ico",
        ".c",
        ".h",
        ".cpp",
        ".rs",
        ".go",
        ".java",
    }
)
_PICTURE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg"})
_MD_PICTURE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)")
_HTML_PICTURE_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)", re.IGNORECASE)
_URL_PREFIXES = ("http://", "https://", "mailto:", "ftp://", "#")

# Regex to match single-backtick inline code (not inside code fences). Like
# Markdown's own, it can end on a later line of its paragraph.
_INLINE_CODE_RE = re.compile(r"(?<!`)(`[^`]+?`)(?!`)")

# A line that opens a list item or an admonition, whose indented lines are text.
_OPENS_INDENTED_TEXT_RE = re.compile(r" {0,3}(?:[-*+]|\d+[.)]|!!!|\?\?\?\+?)\s")

# Regex to match [word] patterns that are NOT part of markdown links. Ivy writes
# a term such as "repr[m0](A1)", so a target that is one bare name is no link.
_MD_LINK_BRACKET_RE = re.compile(r"!?\[([^\]]*)\]\((?=[^)]*[./:#])[^)]+\)")
_ALL_BRACKET_RE = re.compile(r"\[([^\]]+)\]")

# The run of backticks or tildes that opens or closes a fenced code block.
_FENCE_RE = re.compile(r"`{3,}|~{3,}")


# Windows-1252 leaves five bytes undefined. Decoded with "surrogateescape",
# each comes back as the lone surrogate U+DC00 + byte; this table turns that
# surrogate into the latin-1 character for the same byte.
_CP1252_UNDEFINED_AS_LATIN1 = {
    0xDC00 + byte: byte for byte in (0x81, 0x8D, 0x8F, 0x90, 0x9D)
}


def read_md_as_utf8(
    src: Path, on_fallback: Optional[Callable[[Path], None]] = None
) -> str:
    """Read a markdown file as text, whatever its byte encoding.

    UTF-8 is tried first; a byte-order mark at its start is left out of the
    text. A file that is not UTF-8 is read as Windows-1252, which keeps curly
    quotes, dashes and apostrophes. Windows-1252 leaves five bytes undefined
    (0x81, 0x8D, 0x8F, 0x90 and 0x9D); each of those is read alone as latin-1
    reads it, so one stray byte costs the rest of the file none of its
    punctuation, and every file decodes.

    Args:
        src: Path of the markdown file.
        on_fallback: Called with ``src`` when the file is not UTF-8, so that
            the caller can name it; None calls nothing.

    Returns:
        The file's text.
    """
    raw = src.read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="surrogateescape")
    if on_fallback is not None:
        on_fallback(src)
    return text.translate(_CP1252_UNDEFINED_AS_LATIN1)


def picture_targets(text: str) -> list[str]:
    """List the pictures of its own repository that a page shows.

    Args:
        text: The page's Markdown, which can hold HTML ``<img>`` elements.

    Returns:
        Each picture's path as the page writes it, relative to the page.
    """
    targets = [*_MD_PICTURE_RE.findall(text), *_HTML_PICTURE_RE.findall(text)]
    return [t for t in targets if not t.startswith((*_URL_PREFIXES, "/", "data:"))]


def _site_target(path_part: str, linked_from: Path) -> Optional[str]:
    """Find what a link to a file leads to on the site.

    Args:
        path_part: The link's target, without its ``#`` part.
        linked_from: The file that holds the link.

    Returns:
        The target's new path, or None when the site does not have it.
    """
    target = linked_from.parent / path_part
    page = str(Path(path_part).with_suffix(".md"))
    if target.suffix.lower() == ".ivy":
        # The build publishes a source whose own page links to it
        return path_part if target.name == linked_from.name else page
    if target.suffix.lower() == ".html":
        # A page of the manual: on the Ivy website each of them is .html
        made_from = (target.with_suffix(".md"), target.with_suffix(".ivy"))
        return page if any(source.is_file() for source in made_from) else None
    if target.suffix.lower() in _PICTURE_EXTS and target.is_file():
        return path_part
    return None


def inline_reference_links(text: str) -> str:
    """Write each ``[text][key]`` whose key is defined as ``[text](target)``.

    The other helpers of this module know only the inline form:
    ``escape_autorefs`` takes the brackets of a key and of its definition for
    plain text. A term of Ivy code such as ``bfe[3][0]`` has no definition and
    stays as it is.

    Args:
        text: The page's Markdown.

    Returns:
        The Markdown; the definitions of the keys it used are left out.
    """
    targets = {
        key.casefold(): target for key, target in _LINK_DEFINITION_RE.findall(text)
    }
    used = set()

    def _inline(m):
        key = (m.group(2) or m.group(1)).casefold()
        if key not in targets:
            return m.group(0)
        used.add(key)
        return f"[{m.group(1)}]({targets[key]})"

    text = _LINK_BY_KEY_RE.sub(_inline, text)
    return _LINK_DEFINITION_RE.sub(
        lambda m: "" if m.group(1).casefold() in used else m.group(0), text
    )


def strip_non_doc_links(text: str, linked_from: Path) -> str:
    """Strip links to what the site does not have, keeping their text.

    Args:
        text: The page's Markdown.
        linked_from: The file the page is made from, against which its links
            are read.

    Returns:
        The Markdown. A link to an ``.ivy`` file or to an ``.html`` page with a
        source beside ``linked_from`` leads to that file's page.
    """

    def _replace(m):
        display = m.group(2)
        target = m.group(3)
        if any(target.startswith(p) for p in _URL_PREFIXES):
            return m.group(0)
        path_part, hash_sign, fragment = target.partition("#")
        suffix = Path(path_part).suffix.lower()
        if suffix != ".ivy" and suffix not in _NON_DOC_EXTS:
            return m.group(0)
        new_target = _site_target(path_part, linked_from)
        if new_target is None:
            return display
        return f"{m.group(1)}({new_target}{hash_sign}{fragment})"

    text = _MD_LINK_RE.sub(_replace, text)

    def _replace_ref(m):
        target = m.group(3)
        if any(target.startswith(p) for p in _URL_PREFIXES):
            return m.group(0)
        suffix = Path(target.split("#")[0]).suffix.lower()
        if suffix in _NON_DOC_EXTS:
            return ""
        return m.group(0)

    text = _MD_REF_LINK_RE.sub(_replace_ref, text)
    return text


def _inline_to_html(m):
    """Convert a backtick inline code span to an HTML <code> tag.

    The span's ``<``, ``>`` and ``&`` are escaped: a browser reads them as HTML
    inside the tag, where the backticks had made them plain text.
    """
    content = html.escape(m.group(1)[1:-1], quote=False)
    return f"<code>{content}</code>"


def _escape_bare_brackets(line):
    """Escape square brackets that aren't part of markdown links."""
    placeholders = []

    def _protect(m):
        placeholders.append(m.group(0))
        return f"\x00LINK{len(placeholders) - 1}\x00"

    protected = _MD_LINK_BRACKET_RE.sub(_protect, line)
    escaped = _ALL_BRACKET_RE.sub(lambda m: f"\\[{m.group(1)}\\]", protected)
    for i, original in enumerate(placeholders):
        escaped = escaped.replace(f"\x00LINK{i}\x00", original)
    return escaped


def escape_autorefs(text: str) -> str:
    r"""Escape patterns that mkdocs_autorefs misinterprets in Ivy docs.

    Handles two cases:
    1. Backtick inline code (e.g. ``range``) -> ``<code>range</code>``
    2. Bare square brackets (e.g. ``[packet_number]``) -> ``\\[packet_number\\]``

    Both are only applied outside of code blocks. Three or more backticks or
    tildes at the start of a line open a fenced one; a line that starts with
    the same character, at least as many times, closes it. Four spaces after an
    empty line open an indented one, except below a list item or an admonition.

    Args:
        text: The page's markdown.

    Returns:
        The markdown with those patterns escaped.
    """
    fence = None
    after_blank, indented_is_text = True, False
    result, paragraph = [], []

    def close_paragraph():
        joined = _INLINE_CODE_RE.sub(_inline_to_html, "\n".join(paragraph))
        if paragraph:
            result.extend(_escape_bare_brackets(ln) for ln in joined.split("\n"))
        paragraph.clear()

    for line in text.split("\n"):
        run = _FENCE_RE.match(line.strip())
        indented = line.startswith(("    ", "\t"))
        if fence is not None or run:
            close_paragraph()
            if fence is None:
                fence = run.group()
            elif run and run.group().startswith(fence):
                fence = None
            result.append(line)
            after_blank = False
        elif not line.strip():
            close_paragraph()
            result.append(line)
            after_blank = True
        elif indented and after_blank and not indented_is_text:
            # after_blank stays: the next indented line is code as well
            result.append(line)
        else:
            if _OPENS_INDENTED_TEXT_RE.match(line):
                indented_is_text = True
            elif after_blank and not line.startswith(" "):
                indented_is_text = False
            paragraph.append(line)
            after_blank = False
    close_paragraph()
    return "\n".join(result)


def rewrite_links_flat(text, source_rel_path, build_dict, project_root):
    """Rewrite links for a flat-copied doc file.

    Resolves each relative link against the source file's directory, looks it
    up in *build_dict* to find the flat target name, falls back to hierarchy
    path, or strips the link entirely when the target cannot be resolved. A
    package's ``__init__.py`` stands for its docstring, which has a page.
    """
    source_dir = (project_root / source_rel_path).parent
    flat_lookup = {src: Path(dst).name for src, dst in build_dict.items()}

    def _replace(m):
        prefix = m.group(1)
        display = m.group(2)
        target = m.group(3)
        if any(target.startswith(p) for p in _URL_PREFIXES):
            return m.group(0)
        if "#" in target:
            path_part, fragment = target.split("#", 1)
            fragment = "#" + fragment
        else:
            path_part = target
            fragment = ""
        if not path_part:
            return m.group(0)
        suffix = Path(path_part).suffix.lower()
        if suffix == ".ivy":
            path_part = str(Path(path_part).with_suffix(".md"))
            suffix = ".md"
        is_package = Path(path_part).name == "__init__.py"
        if suffix in _NON_DOC_EXTS and not is_package:
            return display
        try:
            resolved = (source_dir / path_part).resolve()
            repo_rel = str(resolved.relative_to(project_root))
        except (ValueError, OSError):
            return display
        if is_package:
            page = page_of_package(repo_rel, project_root)
            return f"{prefix}({page})" if page else display
        if repo_rel in flat_lookup:
            return f"{prefix}({flat_lookup[repo_rel]}{fragment})"
        if repo_rel.startswith("panther/") and (project_root / repo_rel).exists():
            return f"{prefix}({repo_rel}{fragment})"
        return display

    text = _MD_LINK_RE.sub(_replace, text)

    def _replace_ref(m):
        target = m.group(3)
        if any(target.startswith(p) for p in _URL_PREFIXES):
            return m.group(0)
        suffix = Path(target.split("#")[0]).suffix.lower()
        if suffix in _NON_DOC_EXTS:
            return ""
        return m.group(0)

    text = _MD_REF_LINK_RE.sub(_replace_ref, text)
    return text


def copy_md_rewriting_links(
    src: Path,
    dst: Path,
    *,
    source_rel: Optional[str] = None,
    build_dict: Optional[dict[str, str]] = None,
    project_root: Optional[Path] = None,
    linked_from: Optional[Path] = None,
    on_fallback: Optional[Callable[[Path], None]] = None,
):
    """Copy markdown file with link rewriting.

    For *flat* copies: provide ``source_rel``, ``build_dict``, ``project_root``
    to resolve links against the build dictionary.
    For *hierarchy* copies: omit those params -- reference links become inline
    ones and non-doc links are stripped.

    GitHub-style callouts (``> [!NOTE]``) are converted to MkDocs
    admonitions (``!!! note``) automatically.

    Args:
        src: The markdown file to read.
        dst: Where the copy is written, as UTF-8.
        source_rel: The source's path relative to ``project_root``.
        build_dict: Each flat copy's source with its destination.
        project_root: The checkout's directory.
        linked_from: The file against whose place a hierarchy copy's links are
            read, when that is not ``src``.
        on_fallback: Called with ``src`` when the file is not UTF-8, as
            ``read_md_as_utf8`` does.
    """
    text = read_md_as_utf8(src, on_fallback)
    if source_rel is not None and build_dict is not None and project_root is not None:
        text = rewrite_links_flat(text, source_rel, build_dict, project_root)
    else:
        text = strip_non_doc_links(inline_reference_links(text), linked_from or src)
    from panther.tools.docs_gen.convert_admonitions import github_to_mkdocs

    text = github_to_mkdocs(text)
    dst.write_text(text, encoding="utf-8")

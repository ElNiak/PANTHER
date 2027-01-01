"""Link-rewriting helpers for documentation copies.

Provides functions to rewrite markdown links during documentation builds,
handling flat copies, hierarchy copies, non-doc link stripping, and
Ivy-to-Markdown conversion.
"""

import html
import re
from pathlib import Path
from typing import Callable, Optional

_MD_LINK_RE = re.compile(r"(!?\[([^\]]*)\])\(([^)]+)\)")
_MD_REF_LINK_RE = re.compile(r"^(\s*\[([^\]]+)\]:\s+)(\S+)", re.MULTILINE)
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
_URL_PREFIXES = ("http://", "https://", "mailto:", "ftp://", "#")

# Regex to match single-backtick inline code (not inside code fences).
_INLINE_CODE_RE = re.compile(r"(?<!`)(`[^`\n]+?`)(?!`)")

# Regex to match [word] patterns that are NOT part of markdown links.
_MD_LINK_BRACKET_RE = re.compile(r"!?\[([^\]]*)\]\([^)]+\)")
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


def strip_non_doc_links(text):
    """Strip links to non-markdown/non-doc targets, keeping display text."""

    def _replace(m):
        display = m.group(2)
        target = m.group(3)
        if any(target.startswith(p) for p in _URL_PREFIXES):
            return m.group(0)
        path_part = target.split("#")[0]
        if not path_part:
            return m.group(0)
        suffix = Path(path_part).suffix.lower()
        # Rewrite .ivy links to .md
        if suffix == ".ivy":
            new_target = str(Path(path_part).with_suffix(".md"))
            if "#" in target:
                new_target += "#" + target.split("#", 1)[1]
            return f"{m.group(1)}({new_target})"
        if suffix in _NON_DOC_EXTS:
            return display
        return m.group(0)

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

    Both are only applied outside of fenced code blocks. Three or more
    backticks or tildes at the start of a line open one; a line that starts
    with the same character, at least as many times, closes it.

    Args:
        text: The page's markdown.

    Returns:
        The markdown with those patterns escaped.
    """
    fence = None
    lines = text.split("\n")
    result = []
    for line in lines:
        run = _FENCE_RE.match(line.strip())
        if fence is not None:
            if run and run.group().startswith(fence):
                fence = None
            result.append(line)
        elif run:
            fence = run.group()
            result.append(line)
        else:
            line = _INLINE_CODE_RE.sub(_inline_to_html, line)
            line = _escape_bare_brackets(line)
            result.append(line)
    return "\n".join(result)


def rewrite_links_flat(text, source_rel_path, build_dict, project_root):
    """Rewrite links for a flat-copied doc file.

    Resolves each relative link against the source file's directory, looks it
    up in *build_dict* to find the flat target name, falls back to hierarchy
    path, or strips the link entirely when the target cannot be resolved.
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
        if suffix in _NON_DOC_EXTS:
            return display
        try:
            resolved = (source_dir / path_part).resolve()
            repo_rel = str(resolved.relative_to(project_root))
        except (ValueError, OSError):
            return display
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
    on_fallback: Optional[Callable[[Path], None]] = None,
):
    """Copy markdown file with link rewriting.

    For *flat* copies: provide ``source_rel``, ``build_dict``, ``project_root``
    to resolve links against the build dictionary.
    For *hierarchy* copies: omit those params -- only non-doc links are stripped.

    GitHub-style callouts (``> [!NOTE]``) are converted to MkDocs
    admonitions (``!!! note``) automatically.

    Args:
        src: The markdown file to read.
        dst: Where the copy is written, as UTF-8.
        source_rel: The source's path relative to ``project_root``.
        build_dict: Each flat copy's source with its destination.
        project_root: The checkout's directory.
        on_fallback: Called with ``src`` when the file is not UTF-8, as
            ``read_md_as_utf8`` does.
    """
    text = read_md_as_utf8(src, on_fallback)
    if source_rel is not None and build_dict is not None and project_root is not None:
        text = rewrite_links_flat(text, source_rel, build_dict, project_root)
    else:
        text = strip_non_doc_links(text)
    from panther.tools.docs_gen.convert_admonitions import github_to_mkdocs

    text = github_to_mkdocs(text)
    dst.write_text(text, encoding="utf-8")

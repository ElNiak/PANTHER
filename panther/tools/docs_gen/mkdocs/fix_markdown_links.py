#!/usr/bin/env python3
"""Repair broken bare-name links in the tracked markdown files under panther/.

Only the markdown files under ``panther/`` that the project's git repository
tracks are read: never a submodule's files, never an untracked file, never a
tracked symbolic link and never a file reached through a symbolically linked
folder. A link that resolves from its own file is never rewritten. A broken
link is a candidate only when it is a bare file name (no path separator) that
names exactly one tracked file; it is rewritten to that file's path relative to
the linking file, which resolves the same way on GitHub and in the built docs.

A link is what a CommonMark parser (markdown-it-py) reads as an inline link,
``[text](target)`` or ``[text](<target>)``; its text may hold brackets or an
image. Link syntax inside a fenced or indented code block, an inline code span,
an HTML block or inline HTML (comments included) is not a link and is left
alone, and so is a link that carries a title or a #fragment. Only the target's
characters change; every other byte of the file stays as it was.

Changes are listed by default and written only on request. ``panther docs
fix-links`` and this script's ``main()`` both run ``fix_tracked_links``.
"""

import argparse
import bisect
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

# Link targets that are never files: external URLs and anchors.
_NON_FILE_PREFIXES = ("http://", "https://", "#", "mailto:")

# A line break as markdown-it reads one; it splits lines on nothing else.
_LINE_BREAK = re.compile(r"\r\n?|\n")

# Where markdown-it's link rule records, on each link_open token it makes, the
# offsets of the link's target in the inline text it parsed.
_TARGET_KEY = "fix_links_target"

# A target that holds one of these needs angle brackets to stay one target.
_NEEDS_BRACKETS = re.compile(r"[\s()<>]")


class TrackedFilesUnavailable(RuntimeError):
    """The tracked markdown under a project root's ``panther/`` cannot be listed.

    git is missing or fails, or the root's ``panther`` is not a folder that git
    tracks files in (a symbolic link, a submodule, an empty or missing folder).
    """


class _Tracked(NamedTuple):
    """The tracked markdown files to read, and those left out behind a link."""

    files: List[Path]
    behind_linked_folder: List[Path]


def list_tracked_markdown(project_root: Path) -> List[Path]:
    """Return the markdown files under ``panther/`` that the root's git tracks.

    A submodule appears to git as a single gitlink entry, so none of its files
    is listed; untracked files are not listed either.

    Args:
        project_root: Directory holding ``panther/``, inside a git work tree.

    Returns:
        The tracked ``.md`` files under ``panther/`` that exist on disk as
        regular files at their own place under ``panther/``, each once,
        sorted. A tracked symbolic link, and a file whose folder under
        ``panther/`` is a symbolic link, are left out: writing through either
        would change a file somewhere else.

    Raises:
        TrackedFilesUnavailable: ``panther`` is a symbolic link or no folder,
            git is not installed, it cannot list the files (for example, the
            root is not in a git repository), or it tracks no file under
            ``panther/`` (a submodule or an empty folder).
    """
    return _tracked_markdown(project_root).files


def _tracked_markdown(project_root: Path) -> _Tracked:
    """List the tracked markdown under ``panther/``, as ``list_tracked_markdown``.

    Args:
        project_root: Directory holding ``panther/``, inside a git work tree.

    Returns:
        The files ``list_tracked_markdown`` returns, and the tracked files left
        out because their folder under ``panther/`` is a symbolic link.

    Raises:
        TrackedFilesUnavailable: as ``list_tracked_markdown``.
    """
    if (project_root / "panther").is_symlink():
        raise TrackedFilesUnavailable(
            f"{project_root / 'panther'} is a symbolic link, "
            "so it is not PANTHER's source folder"
        )
    if not (project_root / "panther").is_dir():
        raise TrackedFilesUnavailable(
            f"{project_root} holds no panther/ directory, "
            "so it is not PANTHER's project root"
        )
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--", "panther"],
            cwd=project_root,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
        )
    except FileNotFoundError as e:
        raise TrackedFilesUnavailable(
            "git is not installed, so the tracked markdown files cannot be listed"
        ) from e
    if result.returncode != 0:
        detail = result.stderr.strip() or f"git exited with {result.returncode}"
        raise TrackedFilesUnavailable(
            f"git cannot list the tracked files under {project_root}: {detail}"
        )
    names = result.stdout.split("\0")
    if not any(name.startswith("panther/") for name in names):
        raise TrackedFilesUnavailable(
            f"git tracks no file under {project_root / 'panther'}, so it is not "
            "PANTHER's source folder (a submodule or an empty folder)"
        )
    # A file reached through a symbolically linked folder (or that is itself a
    # link) resolves somewhere other than its own place under panther/.
    panther_dir = (project_root / "panther").resolve()
    # An index with unmerged entries lists a path once per stage.
    markdown = dict.fromkeys(name for name in names if name.endswith(".md"))
    files: List[Path] = []
    behind_linked_folder: List[Path] = []
    for name in markdown:
        path = project_root / name
        if not path.is_file() or path.is_symlink():
            continue
        if path.resolve() == panther_dir / Path(name).relative_to("panther"):
            files.append(path)
        else:
            behind_linked_folder.append(path)
    return _Tracked(sorted(files), sorted(behind_linked_folder))


def _blank_but_markers(line: str) -> bool:
    """Tell whether a line holds nothing but whitespace and quote markers.

    CommonMark does not count Unicode whitespace (a no-break space, a line
    separator) as blank, so a paragraph can open with a line that holds only
    such characters. What markdown-it does with that line depends on its
    release: up to 4.3 it strips the line, or most of these characters, from
    the paragraph's text, and later it keeps the line. The map counts it always.

    Args:
        line: One line of the file, without its line break.

    Returns:
        Whether the line is empty once spaces, tabs and ``>`` markers, then any
        Unicode whitespace, are removed.
    """
    return not line.lstrip(" \t>").strip()


class _InlineText:
    """Where the text of one markdown-it inline token lies in the file.

    markdown-it joins a paragraph's or a heading's lines into one inline text:
    each line keeps its source line's text after the indent, the quote marker or
    the list marker before it (and, for an ATX heading, without its ``#``
    markers), and the joined text is stripped of leading and trailing
    whitespace. Some releases strip Unicode whitespace too: a leading line that
    the strip empties is then dropped, while the token's line map still counts
    it. Other releases keep such a line, so the text can open with a blank one.
    Each line of the text is located in the file's own text: the first one at
    or after the map's first line, past lines that hold only whitespace and
    quote markers, or on the one of these that it is, when it is blank itself;
    and each later one on the very next line. When a line cannot be located, no
    later line is, so an offset never maps to the wrong line.

    Args:
        content: The inline token's text.
        line_range: The file lines the token's block covers (its line map).
        atx_heading: The text is an ATX heading's, whose closing ``#`` run
            markdown-it leaves out.
        lines: The file's lines, without their line breaks.
        line_starts: The file offset at which each line starts.
    """

    def __init__(
        self,
        content: str,
        line_range: Tuple[int, int],
        atx_heading: bool,
        lines: List[str],
        line_starts: List[int],
    ):
        # (inline start, inline end, file start) of each located line.
        self._pieces: List[Tuple[int, int, int]] = []
        first, end = line_range[0], min(line_range[1], len(lines))
        number: Optional[int] = None
        offset = 0
        for piece in content.split("\n"):
            core = piece.strip()
            lead = len(piece) - len(piece.lstrip())
            if number is None:
                # The first line: skip leading lines the strip emptied.
                candidates = []
                for n in range(first, end):
                    candidates.append(n)
                    if not _blank_but_markers(lines[n]):
                        break
                if not core:
                    # The strip kept this blank line: it is one of those.
                    kept = [n for n in candidates if lines[n].endswith(piece)]
                    candidates = kept[:1]
            else:
                candidates = [number + 1]
            located = None
            for n in candidates:
                if core and n < end:
                    at = self._locate(lines[n], core, atx_heading)
                    if at is not None:
                        located = n
                        start = offset + lead
                        self._pieces.append(
                            (start, start + len(core), line_starts[n] + at)
                        )
                        break
            if located is None:
                if core:
                    break
                # A blank line stands for the first line it can be, or for the next.
                located = candidates[-1] if candidates else first
            number = located
            offset += len(piece) + 1
        self._starts = [start for start, _, _ in self._pieces]

    @staticmethod
    def _locate(line: str, core: str, atx_heading: bool) -> Optional[int]:
        """Return where a stripped inline line sits in its file line.

        Args:
            line: The file line.
            core: The inline line without its leading and trailing whitespace.
            atx_heading: The line is an ATX heading's.

        Returns:
            The offset of ``core`` in the line, or None when it is not there
            in the place markdown-it took it from.
        """
        # markdown-it reads a NUL character as U+FFFD.
        line = line.replace("\0", "�")
        if atx_heading:
            at = line.find(core, line.find("#") + 1)
        else:
            at = len(line.rstrip()) - len(core)
        return at if at >= 0 and line[at : at + len(core)] == core else None

    def file_offset(self, offset: int) -> Optional[int]:
        """Return the file offset of an offset in the inline text.

        Args:
            offset: An offset in the inline text.

        Returns:
            The matching file offset, or None when the offset lies outside
            every located line.
        """
        index = bisect.bisect_right(self._starts, offset) - 1
        if index < 0:
            return None
        start, end, file_start = self._pieces[index]
        return file_start + offset - start if offset <= end else None


def _target_offsets(state, start: int, end: int) -> Optional[Tuple[int, int, bool]]:
    """Return where an inline link's target lies in the inline text.

    The label and the target are read with markdown-it's own helpers, as its
    link rule reads them, so a label holding brackets or an image and a target
    in angle brackets are found as CommonMark parses them.

    Args:
        state: markdown-it's inline parser state, holding the inline text.
        start: The offset of the link's ``[``.
        end: The offset just after the link's closing ``)``.

    Returns:
        The target's (start, end) offsets, inside any angle brackets, and
        whether it is written in angle brackets; None for a reference link
        (no inline target), an empty target, or a link with a title.
    """
    src = state.src
    label_end = state.md.helpers.parseLinkLabel(state, start, True)
    pos = label_end + 1
    if label_end < 0 or pos >= end or src[pos] != "(":
        return None
    pos += 1
    while pos < end and src[pos] in " \t\n":
        pos += 1
    result = state.md.helpers.parseLinkDestination(src, pos, state.posMax)
    if not result.ok or result.pos <= pos:
        return None
    # Anything but whitespace before the closing parenthesis is a title.
    if src[result.pos : end - 1].strip(" \t\n"):
        return None
    if src[pos] == "<":
        return pos + 1, result.pos - 1, True
    return pos, result.pos, False


def _inline_links(text: str) -> List[Tuple[int, int, bool]]:
    """Return where the target of each inline link of a markdown text lies.

    The text is parsed as CommonMark, so link syntax in a fenced or indented
    code block, an inline code span, an HTML block or inline HTML is not a
    link. A target whose place in the text cannot be traced, or whose text
    there differs from what markdown-it read, is left out.

    Args:
        text: The whole markdown text.

    Returns:
        The (start, end) offsets of each link's target in the text, inside any
        angle brackets, and whether it is written in angle brackets, in order.
    """
    # Imported here, so the docs commands that never run fix-links do not
    # need the parser to import.
    from markdown_it import MarkdownIt
    from markdown_it.rules_inline import link as link_rule

    def record_target(state, silent: bool) -> bool:
        """Run markdown-it's link rule, and note where each link's target lies."""
        start = state.pos
        first_new = len(state.tokens)
        if not link_rule(state, silent):
            return False
        if not silent:
            target = _target_offsets(state, start, state.pos)
            for token in state.tokens[first_new:]:
                if token.type == "link_open":
                    if target is not None:
                        token.meta[_TARGET_KEY] = target
                    break
        return True

    parser = MarkdownIt("commonmark")
    parser.inline.ruler.at("link", record_target)
    tokens = parser.parse(text)

    line_starts = [0]
    lines: List[str] = []
    for line_break in _LINE_BREAK.finditer(text):
        lines.append(text[line_starts[-1] : line_break.start()])
        line_starts.append(line_break.end())
    lines.append(text[line_starts[-1] :])

    links: List[Tuple[int, int, bool]] = []
    for index, token in enumerate(tokens):
        if token.type != "inline" or not token.map or not token.children:
            continue
        previous = tokens[index - 1] if index else None
        inline = _InlineText(
            token.content,
            (token.map[0], token.map[1]),
            previous is not None
            and previous.type == "heading_open"
            and previous.markup.startswith("#"),
            lines,
            line_starts,
        )
        for child in token.children:
            target = child.meta.get(_TARGET_KEY) if child.type == "link_open" else None
            if target is None:
                continue
            start = inline.file_offset(target[0])
            end = inline.file_offset(target[1])
            if (
                start is not None
                and end is not None
                and start < end
                and text[start:end] == token.content[target[0] : target[1]]
            ):
                links.append((start, end, target[2]))
    return links


def _candidates(
    link_url: str, linking_file: Path, tracked_by_name: Dict[str, List[Path]]
) -> List[Path]:
    """Return the tracked files that a broken bare-name link may mean.

    Args:
        link_url: The link target as written.
        linking_file: The markdown file that holds the link.
        tracked_by_name: Every tracked markdown file, keyed by its file name.

    Returns:
        No file for an external or anchor link, a link with a path separator,
        or a link that resolves from its own file; otherwise every tracked
        file with that name.
    """
    if (
        not link_url
        or link_url.startswith(_NON_FILE_PREFIXES)
        or "/" in link_url
        or "\\" in link_url
        or (linking_file.parent / link_url).exists()
    ):
        return []
    return tracked_by_name.get(link_url, [])


def rewrite_links(
    md_file: Path, tracked_by_name: Dict[str, List[Path]]
) -> Tuple[str, List[Tuple[str, str]], List[str]]:
    """Rewrite the broken bare-name links of one markdown file, in memory.

    Only what CommonMark reads as an inline link counts, written as
    ``[text](target)`` or ``[text](<target>)``, whatever its text holds; link
    syntax in code, in an HTML block or in inline HTML is neither rewritten nor
    reported, and a link with a title is left as written. A rewrite changes the
    target's characters and nothing else in the text, adding angle brackets
    only when the new target would otherwise not stay one target.

    Args:
        md_file: The markdown file to read.
        tracked_by_name: Every tracked markdown file, keyed by its file name.

    Returns:
        The file's new text, each (original, rewritten) link, and each broken
        link left as written because more than one tracked file has its name.

    Raises:
        UnicodeDecodeError: The file is not UTF-8.
    """
    text = md_file.read_bytes().decode("utf-8")
    changes: List[Tuple[str, str]] = []
    ambiguous: List[str] = []
    pieces: List[str] = []
    pos = 0
    for start, end, bracketed in _inline_links(text):
        link_url = text[start:end]
        candidates = _candidates(link_url, md_file, tracked_by_name)
        if len(candidates) == 1:
            fixed_url = Path(os.path.relpath(candidates[0], md_file.parent)).as_posix()
            changes.append((link_url, fixed_url))
            needs_brackets = not bracketed and _NEEDS_BRACKETS.search(fixed_url)
            pieces.append(text[pos:start])
            pieces.append(f"<{fixed_url}>" if needs_brackets else fixed_url)
            pos = end
        elif candidates:
            ambiguous.append(link_url)
    pieces.append(text[pos:])
    return "".join(pieces), changes, ambiguous


def fix_tracked_links(project_root: Path, apply: bool = False) -> int:
    """List, or write, the link repairs of the tracked markdown under panther/.

    Args:
        project_root: Directory holding ``panther/``, inside a git work tree.
        apply: Write the rewritten files; otherwise only list the changes.

    Returns:
        2 when the root's ``panther`` is a symbolic link or no directory, or
        git cannot list the tracked files or tracks none under it; 1 on a dry
        run that found a link to rewrite; 0 otherwise.
    """
    try:
        tracked = _tracked_markdown(project_root)
    except TrackedFilesUnavailable as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    md_files = tracked.files
    for skipped in tracked.behind_linked_folder:
        rel_path = skipped.relative_to(project_root).as_posix()
        print(f"Warning: {rel_path} lies under a symbolically linked folder, skipping")

    tracked_by_name: Dict[str, List[Path]] = {}
    for md_file in md_files:
        tracked_by_name.setdefault(md_file.name, []).append(md_file)

    total_changes = 0
    files_with_changes = 0
    for md_file in md_files:
        rel_path = md_file.relative_to(project_root).as_posix()
        try:
            new_text, changes, ambiguous = rewrite_links(md_file, tracked_by_name)
        except UnicodeDecodeError:
            print(f"Warning: could not read {rel_path} as UTF-8, skipping")
            continue
        for link_url in ambiguous:
            print(f"{rel_path}: {link_url} names several tracked files, left as is")
        if not changes:
            continue
        files_with_changes += 1
        total_changes += len(changes)
        print(rel_path)
        for original, fixed in changes:
            print(f"    {original} -> {fixed}")
        if apply:
            md_file.write_bytes(new_text.encode("utf-8"))

    if not total_changes:
        print(f"No link to rewrite in {len(md_files)} tracked markdown file(s).")
        return 0
    if apply:
        print(f"Rewrote {total_changes} link(s) in {files_with_changes} file(s).")
        return 0
    print(
        f"{total_changes} link(s) to rewrite in {files_with_changes} file(s); "
        "run with --apply to write them."
    )
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    """Run the link repair on the project root, as ``panther docs fix-links`` does.

    Args:
        argv: The arguments after the program name; None reads ``sys.argv``.

    Returns:
        The exit status ``fix_tracked_links`` gives.
    """
    from panther.cli.core.base import find_project_root

    # A literal, not the module docstring: ``python -OO`` strips docstrings.
    parser = argparse.ArgumentParser(
        description="Repair broken bare-name links in the tracked markdown "
        "files under panther/."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the rewritten links; without it, only list them.",
    )
    args = parser.parse_args(argv)
    return fix_tracked_links(find_project_root(), apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())

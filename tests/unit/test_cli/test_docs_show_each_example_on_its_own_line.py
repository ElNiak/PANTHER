"""The generated documentation shows each CLI example on its own line.

Two pages show a command's docstring. The CLI reference renders click's help
through mkdocs-click, from a copy of the command whose help texts are turned
into Markdown, without the lines that hold only click's no-rewrap marker. The
API pages render each command's callback through griffe and mkdocstrings, with
the extensions mkdocs.yml lists. Markdown keeps line breaks only inside a code
block, so an example line stays on a line of its own only when it is a line of
a ``<pre>`` block.

These tests render both pages' Markdown with Python-Markdown and read each
command's example lines, a ``panther`` command or the ``#`` comment above one,
in the ``<pre>`` blocks of that command's own part of the page.
"""

import html
import inspect
import re
import sys
from pathlib import Path

import click
import pytest
import yaml

griffe = pytest.importorskip("griffe")
markdown = pytest.importorskip("markdown")
pytest.importorskip("mkdocs_click")

import panther  # noqa: E402
from panther.cli.core.main import cli  # noqa: E402

_REPO_ROOT = Path(panther.__file__).resolve().parent.parent

# Edits waiting on these two docstrings will rewrite them, so they are left
# out until those edits land, as the --help test leaves them out.
_LEFT_OUT = (("config", "validate"), ("plugins",))

_HEADING = re.compile(r'<h[1-6][^>]*\sid="([^"]+)"[^>]*>')
_PRE = re.compile(r"<pre[^>]*>(.*?)</pre>", re.DOTALL)
_TAG = re.compile(r"<[^>]+>")


def _command_paths(command, path=()):
    """Yield the path and command of ``command`` and of every command below it."""
    yield path, command
    if isinstance(command, click.Group):
        for name, sub in sorted(command.commands.items()):
            yield from _command_paths(sub, path + (name,))


_COMMANDS = [
    (path, command) for path, command in _command_paths(cli) if path not in _LEFT_OUT
]


def _example_lines(command):
    """Return the docstring lines of ``command`` that are an example or its comment."""
    return [
        line.strip()
        for line in (command.help or "").splitlines()
        if line.strip().startswith(("panther ", "# "))
    ]


def _pre_lines(rendered):
    """Return each line of the ``<pre>`` blocks of ``rendered``, stripped."""
    return {
        line.strip()
        for block in _PRE.findall(rendered)
        for line in html.unescape(_TAG.sub("", block)).splitlines()
    }


def _missing_lines(rendered_by_path):
    """Return each command's example lines that are no line of its ``<pre>`` blocks."""
    missing = {}
    for path, command in _COMMANDS:
        lines = _pre_lines(rendered_by_path[path])
        outside = [line for line in _example_lines(command) if line not in lines]
        if outside:
            missing[" ".join(path) or "panther"] = outside
    return missing


def _slug(path):
    """Return the heading id mkdocs-click gives the command at ``path``."""
    from markdown.extensions.toc import slugify

    return slugify(" ".join(("panther", *path)), "-")


def _cli_reference_sections():
    """Render the CLI reference page and split it at each command's heading."""
    source = (_REPO_ROOT / "docs_src" / "reference" / "cli.md").read_text()
    # mkdocs-click writes heading ids only when attr_list is registered before
    # it, as mkdocs.yml's markdown_extensions list registers it.
    rendered = markdown.markdown(
        source, extensions=["attr_list", "mkdocs-click", "fenced_code"]
    )
    starts = [(match.start(), match.group(1)) for match in _HEADING.finditer(rendered)]
    ends = [start for start, _ in starts[1:]] + [len(rendered)]
    return {slug: rendered[start:end] for (start, slug), end in zip(starts, ends)}


class _IgnoreTags(yaml.SafeLoader):
    """A safe loader that reads any tagged node as None."""


_IgnoreTags.add_multi_constructor("", lambda loader, suffix, node: None)


def _mkdocs_in_repo_extensions():
    """Return the griffe extensions mkdocs.yml lists that are files of this repository.

    Each such entry is a path relative to the repository root, then a colon and
    the extension class.
    """
    config = yaml.load(
        (_REPO_ROOT / "mkdocs.yml").read_text(encoding="utf-8"), Loader=_IgnoreTags
    )
    plugin = next(
        entry["mkdocstrings"]
        for entry in config["plugins"]
        if isinstance(entry, dict) and "mkdocstrings" in entry
    )
    entries = plugin["handlers"]["python"]["options"]["extensions"]
    return [
        entry
        for entry in entries
        if isinstance(entry, str) and (_REPO_ROOT / entry.split(":")[0]).is_file()
    ]


@pytest.fixture(scope="module")
def api_docstrings():
    """Load ``panther.cli`` as mkdocstrings does, with mkdocs.yml's in-repo extensions.

    Returns:
        The griffe docstring of each walked command's callback, by command path.
    """
    entries = _mkdocs_in_repo_extensions()
    # griffe loads an extension file as a top-level module named after the file.
    names = [Path(entry.split(":")[0]).stem for entry in entries]
    try:
        extensions = griffe.load_extensions(
            *(str(_REPO_ROOT / entry) for entry in entries)
        )
        package = griffe.load(
            "panther.cli",
            search_paths=[str(_REPO_ROOT)],
            extensions=extensions,
            allow_inspection=False,
            docstring_parser="google",
        )
    finally:
        for name in names:
            sys.modules.pop(name, None)
    docstrings = {}
    for path, command in _COMMANDS:
        function = inspect.unwrap(command.callback)
        module = function.__module__[len("panther.cli.") :]
        docstrings[path] = package[module][function.__qualname__].docstring
    return docstrings


def _render_sections(docstring):
    """Render each section griffe parsed from ``docstring`` through Markdown."""
    texts = []
    for section in docstring.parsed:
        kind = section.kind.value
        if kind == "text":
            texts.append(section.value)
        elif kind == "admonition":
            texts.append(section.value.description)
        elif kind == "examples":
            texts.extend(text for _, text in section.value)
    return "\n".join(
        markdown.markdown(text, extensions=["fenced_code"]) for text in texts
    )


def test_mkdocs_lists_the_docstring_extension():
    """The mkdocstrings options load the extension that drops click's marker lines."""
    assert (
        "panther/tools/docs_gen/mkdocs/griffe_docstring_markdown.py"
        ":DocstringMarkdownExtension"
    ) in _mkdocs_in_repo_extensions()


def test_the_cli_reference_shows_each_example_on_its_own_line():
    """Each example line is a whole line of a code block in its command's section."""
    sections = _cli_reference_sections()

    absent = [path for path, _ in _COMMANDS if _slug(path) not in sections]
    assert absent == [], absent
    assert _missing_lines({path: sections[_slug(path)] for path, _ in _COMMANDS}) == {}


def test_the_api_pages_show_each_example_on_its_own_line(api_docstrings):
    """Each example line is a whole line of a code block on its callback's page."""
    rendered = {path: _render_sections(api_docstrings[path]) for path, _ in _COMMANDS}

    assert _missing_lines(rendered) == {}


def test_the_api_pages_hold_no_backspace(api_docstrings):
    """No callback's docstring keeps click's marker for the API page."""
    with_marker = [
        " ".join(path) or "panther"
        for path, docstring in api_docstrings.items()
        if "\b" in docstring.value
    ]

    assert with_marker == []


def test_only_the_ivy_group_has_an_examples_section(api_docstrings):
    """No command but ivy gains an Examples section on its API page."""
    with_examples = [
        path
        for path, docstring in api_docstrings.items()
        if any(section.kind.value == "examples" for section in docstring.parsed)
    ]
    expected = [("ivy",)] if ("ivy",) in api_docstrings else []

    assert with_examples == expected


def test_the_copy_for_the_page_leaves_the_help_of_panther_as_it_is():
    """``panther --help`` keeps click's markers; only the page's copy loses them."""
    from panther.tools.docs_gen.mkdocs import cli_for_docs

    for (path, command), (_, copied) in zip(
        _command_paths(cli), _command_paths(cli_for_docs.cli)
    ):
        assert copied is not command, path
        assert "\b" not in (copied.help or ""), path
    assert "\b" in cli.commands["create"].commands["plugin"].help


def test_the_walk_reads_example_lines():
    """The checks have example lines to read, so they cannot pass on none."""
    assert sum(len(_example_lines(command)) for _, command in _COMMANDS) > 100


@pytest.mark.parametrize("path", _LEFT_OUT, ids=[" ".join(p) for p in _LEFT_OUT])
def test_each_left_out_path_still_names_a_command(path):
    """A path left out of the checks names a command the tree still has."""
    assert path in [walked for walked, _ in _command_paths(cli)]

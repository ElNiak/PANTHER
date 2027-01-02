"""A docstring becomes Markdown that shows what the source says."""

import inspect

import pytest

from panther.tools.docs_gen.docstring_markdown import (
    docstring_to_markdown,
    docstring_to_page,
)


def _clean(text: str) -> str:
    return inspect.cleandoc(text)


@pytest.mark.parametrize(
    ("text", "markdown"),
    [
        ("writes <kind>/<name>.py", "writes &lt;kind>/&lt;name>.py"),
        ("runs --command=<script> x", "runs --command=&lt;script> x"),
        ("see `<a>` and ``<b>``", "see `<a>` and ``<b>``"),
        ("a `span\nwith <a>` and <b>", "a `span\nwith <a>` and &lt;b>"),
        ("1 < 2, a <- b, <https://x.org>", "1 < 2, a <- b, <https://x.org>"),
        ("in __pycache__ or `__all__`", "in `__pycache__` or `__all__`"),
        ("module.__all__ stays", "module.__all__ stays"),
        ("as :meth:`read` does", "as `read` does"),
        (":func:`~a.b.read` and :class:`C <a.C>`", "`read` and `C`"),
    ],
)
def test_names_stay_visible(text, markdown):
    """What Markdown or Sphinx would take for markup is shown as written."""
    assert docstring_to_markdown(text) == markdown


@pytest.mark.parametrize(
    ("text", "markdown"),
    [
        ("Does:\n• one\n• two", "Does:\n\n- one\n- two"),
        ("Does:\n\n- one\n  more\n- two", "Does:\n\n- one\n  more\n- two"),
        ("Does (now):\n    1. one\n    2. two", "Does (now):\n\n1. one\n2. two"),
        ("Does two\nthings\n- one", "Does two\nthings\n\n- one"),
    ],
)
def test_a_list_is_parted_from_its_introduction(text, markdown):
    """Without an empty line, Markdown joins the items to one paragraph."""
    assert docstring_to_markdown(text) == markdown


def test_a_list_in_the_text_of_an_argument_stays_its_text():
    """The list may not move left of the eight columns where that text begins."""
    docstring = _clean(
        """
        Args:
            mode: One of:
                - a
                - b
            other: A name.
        """
    )

    assert docstring_to_markdown(docstring).split("\n") == [
        "Args:",
        "    mode: One of:",
        "",
        "        - a",
        "        - b",
        "    other: A name.",
    ]


def test_a_list_below_its_title_stays_there():
    """An empty line after the title would undo griffe's admonition."""
    docstring = "Key ideas:\n    - a\n    - b"

    assert docstring_to_markdown(docstring) == docstring


CODE = [
    "```yaml\ntests:\n  - <name>\n```",
    "Text.\n\n    tests:\n      - <name>\n\n      - :meth:`x`",
    ">>> f('<a>')\n'<a>'",
    "Examples:\n    >>> f('<a>')\n    '<a>'",
    "Args:\n    a: Text.\n\n            code <a>",
    "tests:\n  - name",
]


@pytest.mark.parametrize("docstring", CODE)
def test_code_stays_as_it_is(docstring):
    """Fenced and indented blocks, sessions and YAML keep every character."""
    assert docstring_to_markdown(docstring) == docstring


def test_a_double_colon_announces_code():
    """One colon is left of it, and the block that follows is code."""
    assert (
        docstring_to_markdown("Usage::\n\n    run <a>\n\nThen <b>.")
        == "Usage:\n\n    run <a>\n\nThen &lt;b>."
    )


def test_a_paragraph_click_prints_line_by_line_keeps_its_lines():
    """The marker goes, each line but the last breaks, and code stays code."""
    assert (
        docstring_to_markdown(
            "Run.\n\n\b\nKinds:\n  one\n  two\n\nText\nmore.\n\n\b\n    run <a>"
        )
        == "Run.\n\nKinds:  \n  one  \n  two\n\nText\nmore.\n\n    run <a>"
    )


def test_the_extension_rewrites_every_docstring_of_a_package(tmp_path):
    """Modules, classes, functions and attributes are reached; bare ones stay bare."""
    griffe = pytest.importorskip("griffe")
    from panther.tools.docs_gen.mkdocs.griffe_docstring_markdown import (
        DocstringMarkdownExtension,
    )

    (tmp_path / "docstring_sample.py").write_text(
        '"""A <m>."""\n\n\nclass C:\n    """A <c>."""\n\n    x: int = 1\n    """A <x>."""'
        '\n\n    def f(self):\n        """A <f>."""\n\n    def bare(self):\n        pass\n'
    )
    module = griffe.load(
        "docstring_sample",
        search_paths=[str(tmp_path)],
        extensions=griffe.load_extensions(DocstringMarkdownExtension),
        allow_inspection=False,
    )

    found = [module, module["C"], module["C.x"], module["C.f"]]
    assert [o.docstring.value for o in found] == [f"A &lt;{n}>." for n in "mcxf"]
    assert module["C.bare"].docstring is None


def test_a_page_has_a_heading_for_each_section():
    """Text and lists lose the indentation of their section; code is fenced."""
    docstring = _clean(
        """
        The System.

        Made of parts.

        Parts:
            - a
            - b

        Layout::

            a/  <- first

        See:
        nothing below.
        """
    )

    assert docstring_to_page(docstring) == _clean(
        """
        # The System


        Made of parts.

        ## Parts

        - a
        - b

        ## Layout

        ```text
        a/  <- first
        ```

        See:
        nothing below.
        """
    )

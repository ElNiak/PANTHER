"""The griffe extension drops click's marker lines and nothing else."""

import inspect

import pytest

griffe = pytest.importorskip("griffe")

from panther.tools.docs_gen.mkdocs.griffe_click_markers import (  # noqa: E402
    ClickMarkerLinesExtension,
)

_MODULE = '''
def marked():
    """Run a command.

    \\b
    Examples:

      \\b
        # Run it
        tool run --fast
    \\b  x
    """


def unmarked():
    """Run a command.

    Examples:
        tool run --fast   # comment\\b
    """


def bare():
    pass
'''


def _load(tmp_path, extensions):
    """Load the sample module from ``tmp_path`` with ``extensions``."""
    (tmp_path / "click_marker_sample.py").write_text(_MODULE)
    return griffe.load(
        "click_marker_sample",
        search_paths=[str(tmp_path)],
        extensions=extensions,
        allow_inspection=False,
    )


def test_marker_lines_are_removed_and_other_lines_kept(tmp_path):
    """Only the lines that hold the marker alone go; the rest stay byte for byte."""
    (tmp_path / "plain").mkdir()
    (tmp_path / "strip").mkdir()
    plain = _load(tmp_path / "plain", None)
    stripped = _load(
        tmp_path / "strip", griffe.load_extensions(ClickMarkerLinesExtension)
    )

    before = plain["marked"].docstring.value.split("\n")
    after = stripped["marked"].docstring.value.split("\n")

    assert after == [line for line in before if line.strip() != "\b"]
    assert len(before) - len(after) == 2
    assert "\b  x" in after
    assert after == inspect.cleandoc(
        "Run a command.\n\nExamples:\n\n    # Run it\n    tool run --fast\n\b  x"
    ).split("\n")


def test_a_docstring_without_a_marker_line_is_unchanged(tmp_path):
    """A backspace inside a line of text is no marker line."""
    (tmp_path / "plain").mkdir()
    (tmp_path / "strip").mkdir()
    plain = _load(tmp_path / "plain", None)
    stripped = _load(
        tmp_path / "strip", griffe.load_extensions(ClickMarkerLinesExtension)
    )

    assert stripped["unmarked"].docstring.value == plain["unmarked"].docstring.value
    assert "\b" in stripped["unmarked"].docstring.value


def test_a_function_without_a_docstring_loads(tmp_path):
    """The extension leaves a function with no docstring without one."""
    stripped = _load(tmp_path, griffe.load_extensions(ClickMarkerLinesExtension))

    assert stripped["bare"].docstring is None

"""The YAML editor treats its parser's ``ValueError`` as invalid YAML.

PyYAML raises a plain ``ValueError``, not a ``YAMLError``, for some values,
such as a date that does not exist.
``YamlEditor.validate`` returns that error's message and
``YamlEditor.get_as_dict`` returns ``None``, as both do for a syntax error.
The editor is the real one over a stand-in CodeMirror widget.
"""

import importlib
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def editor_holding(monkeypatch):
    """Return a function that builds a ``YamlEditor`` holding the given text."""
    # Imported here, not at file top, so the editor is the module now in
    # sys.modules even after a test that reloads panther.
    module = importlib.import_module("panther.webapp.components.forms.yaml_editor")

    def make_codemirror(text, **_kwargs):
        widget = MagicMock(value=text)
        widget.classes.return_value = widget
        widget.style.return_value = widget
        return widget

    monkeypatch.setattr(module, "ui", MagicMock(codemirror=make_codemirror))
    return module.YamlEditor


TEXT_THAT_DOES_NOT_LOAD = pytest.mark.parametrize(
    "text",
    ["when: 2024-02-30\n", "count: !!int ten\n", "tests: [a, b\n"],
    ids=[
        "a-date-that-does-not-exist",
        "a-tagged-integer-that-is-a-word",
        "a-syntax-error",
    ],
)


@TEXT_THAT_DOES_NOT_LOAD
def test_validate_returns_a_message_for_text_that_does_not_load(editor_holding, text):
    """validate() returns the parser's message, never an empty one."""
    assert editor_holding(text).validate()


@TEXT_THAT_DOES_NOT_LOAD
def test_get_as_dict_returns_none_for_text_that_does_not_load(editor_holding, text):
    """get_as_dict() returns None instead of raising."""
    assert editor_holding(text).get_as_dict() is None


def test_text_that_loads_gives_no_message_and_its_dict(editor_holding):
    """A date that exists passes validate(), and get_as_dict() returns the mapping."""
    editor = editor_holding("name: t\nwhen: 2024-02-29\n")

    assert editor.validate() is None
    assert editor.get_as_dict()["name"] == "t"

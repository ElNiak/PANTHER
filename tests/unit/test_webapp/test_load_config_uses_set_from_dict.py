"""A config loaded into the Config Builder reaches the YAML tab through set_from_dict.

Both load paths go through ``YamlEditor.set_from_dict``: the Load Config File
dialog, and the automatic load after a click on a topology node.  The YAML tab
then shows the same text as the inline dump did before (block style, key order
kept).  A loaded config with no tests empties the test editor, so none of
the previous load's tests stays behind.  The page is rendered with NiceGUI's
``ui`` replaced by mocks; the editor is the real ``YamlEditor`` over a
stand-in CodeMirror widget.
"""

import importlib
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, create_autospec

import pytest
import yaml

CONFIG_PATH = "experiment-config/base/loaded.yaml"
# The form widgets the page imports when it renders, by defining module: each
# package re-exports a function named like its module, so a dotted patch
# target would resolve to the function.
FORM_PARTS = (
    ("panther.webapp.components.forms.config_form_panel", "config_form_panel"),
    ("panther.webapp.components.forms.test_list_editor", "TestListEditor"),
    ("panther.webapp.components.status.error_boundary", "error_boundary"),
)
LOADED = {
    "tests": [{"name": "picoquic pair", "services": {"server": {"timeout": 5}}}],
    "logging": {"level": "INFO"},
}
TWO_TESTS = {
    "tests": [
        {"name": "first pair", "services": {"server": {"timeout": 5}}},
        {"name": "second pair", "services": {"server": {"timeout": 5}}},
    ]
}


class _CodeMirror:
    """Stand-in for ``ui.codemirror``: keeps the text a user would see."""

    def __init__(self, value="", **_kwargs):
        self.value = value

    def classes(self, *_args):
        return self

    def style(self, *_args):
        return self

    def on_value_change(self, _callback):
        return self


def _on_click(page_ui, label):
    """Return the click handler of the last button labelled *label*.

    Each Load Config File click opens a new dialog with its own Load button,
    so the last one is the open dialog's.
    """
    for call in reversed(page_ui.button.call_args_list):
        if call.args and call.args[0] == label:
            return call.kwargs["on_click"]
    raise AssertionError(f"no {label!r} button")


@pytest.fixture
def builder(monkeypatch, connect_browser):
    """Patch the Config Builder's collaborators and record set_from_dict calls."""
    # Imported here, not at file top, so the page and its editor are the
    # modules now in sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.config_builder")
    editor_module = importlib.import_module(
        "panther.webapp.components.forms.yaml_editor"
    )
    page_ui = MagicMock()
    editor_ui = MagicMock()
    editor_ui.codemirror = _CodeMirror
    storage = {}
    config_service = MagicMock()
    config_service.return_value.load_config.return_value = LOADED
    config_service.return_value.list_configs.return_value = []
    config_service.return_value.get_default_yaml.return_value = "tests: []\n"

    # The page of the address that a click opens; its browser connects at once.
    client = page_ui.context.client
    client.request.query_params = {"source": "topology"}
    client.on_connect = lambda handler: connect_browser(client, handler)
    monkeypatch.setattr(page, "ui", page_ui)
    # The real helper calls NiceGUI's ui.notify, which can raise outside a page,
    # depending on the tests that ran before this one.
    monkeypatch.setattr(page, "notify_success", create_autospec(page.notify_success))
    monkeypatch.setattr(page, "ConfigService", config_service)
    monkeypatch.setattr(editor_module, "ui", editor_ui)
    monkeypatch.setattr(
        "nicegui.app", SimpleNamespace(storage=SimpleNamespace(tab=storage))
    )
    for module, name in FORM_PARTS:
        monkeypatch.setattr(importlib.import_module(module), name, MagicMock())

    calls = []
    editor_class = page.YamlEditor
    set_from_dict = editor_class.set_from_dict

    def recording_set_from_dict(editor, data):
        calls.append((editor, data))
        set_from_dict(editor, data)

    monkeypatch.setattr(editor_class, "set_from_dict", recording_set_from_dict)
    return SimpleNamespace(page=page, ui=page_ui, storage=storage, calls=calls)


def _expected_text():
    return yaml.dump(LOADED, default_flow_style=False, sort_keys=False)


def test_load_config_file_fills_the_yaml_tab_through_set_from_dict(builder):
    """Load Config File hands the loaded dict to set_from_dict once."""
    builder.page.content()
    _on_click(builder.ui, "Load Config File")()
    builder.ui.input.return_value.classes.return_value.value = CONFIG_PATH
    _on_click(builder.ui, "Load")()

    assert len(builder.calls) == 1
    editor, data = builder.calls[0]
    assert data == LOADED
    assert editor.value == _expected_text()


class _TestList:
    """Stand-in for ``TestListEditor``: keeps the tests a user would see."""

    def __init__(self):
        self.tests = []

    def set_value(self, tests, open_index=None):
        self.tests = list(tests)

    def get_value(self):
        return list(self.tests)


@pytest.mark.parametrize("no_tests", [{"tests": []}, {}], ids=["empty", "missing"])
def test_loading_a_config_without_tests_empties_the_test_editor(
    builder, monkeypatch, no_tests
):
    """A load with no tests leaves none of the previous load's tests behind.

    A config with no ``tests`` key empties the editor as an empty list does.
    """
    test_lists = []

    def make_test_list():
        test_lists.append(_TestList())
        return test_lists[-1]

    monkeypatch.setattr(
        importlib.import_module("panther.webapp.components.forms.test_list_editor"),
        "TestListEditor",
        make_test_list,
    )
    service = builder.page.ConfigService.return_value
    builder.page.content()
    (test_list,) = test_lists

    for config, tests in ((TWO_TESTS, TWO_TESTS["tests"]), (no_tests, [])):
        service.load_config.return_value = config
        _on_click(builder.ui, "Load Config File")()
        builder.ui.input.return_value.classes.return_value.value = CONFIG_PATH
        _on_click(builder.ui, "Load")()
        assert test_list.tests == tests


def test_a_topology_click_fills_the_yaml_tab_through_set_from_dict(builder):
    """The load after a topology node click also goes through set_from_dict."""
    builder.storage["topology_nav"] = {
        "timestamp": time.time(),
        "source": "topology",
        "config_path": CONFIG_PATH,
        "test_index": "0",
        "service_id": "server",
        "service_name": "server",
    }
    builder.page.content()
    deferred = [
        call.args[1]
        for call in builder.ui.timer.call_args_list
        if call.kwargs.get("once")
    ]
    assert len(deferred) == 1
    deferred[0]()

    assert len(builder.calls) == 1
    editor, data = builder.calls[0]
    assert data == LOADED
    assert editor.value == _expected_text()

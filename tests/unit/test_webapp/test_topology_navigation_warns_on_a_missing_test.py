"""A topology click whose test index names no test warns, then opens the clamped test.

The topology page hands the Config Builder a config path and a test index.
The Config Builder reads ``tests.<index>`` from the tests its forms show (the
dict entries of the config's ``tests`` list); when that names no test (past
the end, negative or not a number), a warning toast names the missing test,
and the clamped test opens: the last one for an index past the end, the first
otherwise.  Both toasts number tests from 1, as the test panels do.  A config
with no test gives one warning, empties the test editor and opens nothing.
A warning is sent only once the load got that far: a load that fails before
it shows only its error toast.  The no-tests warning comes after the forms and
the YAML editor took the config; the missing-test warning comes after the
attempt to open the clamped test's panel, whether or not a panel opened, and
also when the Test editor failed to build and the page kept its other forms.

The page is rendered with NiceGUI's ``ui`` replaced by one mock, shared with
the notification helpers, so every toast is a ``notify`` call on it; the form
widgets are mocks, and the deferred topology load is called by hand.
"""

import importlib
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

CONFIG_PATH = "experiment-config/base/two_tests.yaml"
TWO_TESTS = {
    "tests": [
        {"name": "first pair", "services": {"server": {"timeout": 5}}},
        {"name": "second pair", "services": {"server": {"timeout": 5}}},
    ]
}
# The form widgets the Config Builder imports when it renders, by defining
# module: each package re-exports a function named like its module, so a
# dotted patch target would resolve to the function.
FORM_PARTS = (
    ("panther.webapp.components.forms.config_form_panel", "config_form_panel"),
    ("panther.webapp.components.status.error_boundary", "error_boundary"),
)


@pytest.fixture
def topology_click(monkeypatch, connect_browser):
    """Return a function that renders the page and runs one topology load."""
    # Imported here, not at file top, so the page and its helpers are the
    # modules now in sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.config_builder")
    notifications = importlib.import_module(
        "panther.webapp.components.status.notifications"
    )
    editor_module = importlib.import_module(
        "panther.webapp.components.forms.yaml_editor"
    )
    page_ui = MagicMock()
    test_editor = MagicMock()
    service = MagicMock()
    service.list_configs.return_value = []
    service.get_default_yaml.return_value = "tests: []\n"
    storage = {}

    # The page of the address that a click opens; its browser connects at once.
    client = page_ui.context.client
    client.request.query_params = {"source": "topology"}
    client.on_connect = lambda handler: connect_browser(client, handler)
    monkeypatch.setattr(page, "ui", page_ui)
    monkeypatch.setattr(notifications, "ui", page_ui)
    monkeypatch.setattr(editor_module, "ui", MagicMock())
    monkeypatch.setattr(page, "ConfigService", lambda: service)
    monkeypatch.setattr(
        "nicegui.app", SimpleNamespace(storage=SimpleNamespace(tab=storage))
    )
    boundary_module = importlib.import_module(
        "panther.webapp.components.status.error_boundary"
    )
    # Kept before the mock replaces it, for a click whose Test editor fails.
    real_boundary = boundary_module.error_boundary
    test_list_module = importlib.import_module(
        "panther.webapp.components.forms.test_list_editor"
    )
    for module, name in FORM_PARTS:
        monkeypatch.setattr(importlib.import_module(module), name, MagicMock())
    monkeypatch.setattr(test_list_module, "TestListEditor", lambda: test_editor)

    def click(
        config,
        test_index,
        *,
        open_error=None,
        set_error=None,
        editor_error=None,
        panel_opens=True,
        without_open_test=False,
        without_test_editor=False,
    ):
        service.load_config.return_value = config
        test_editor.open_test.side_effect = open_error
        test_editor.open_test.return_value = panel_opens
        if without_open_test:
            del test_editor.open_test
        storage["topology_nav"] = {
            "timestamp": time.time(),
            "source": "topology",
            "config_path": CONFIG_PATH,
            "test_index": test_index,
            "service_id": "server",
            "service_name": "server",
        }
        if without_test_editor:

            def failing_test_list_editor():
                raise RuntimeError("the Test editor failed to build")

            monkeypatch.setattr(
                test_list_module, "TestListEditor", failing_test_list_editor
            )
            # The real boundary keeps the page and draws its error card.
            monkeypatch.setattr(boundary_module, "error_boundary", real_boundary)
            monkeypatch.setattr(boundary_module, "ui", page_ui)
        page.content()
        # Set after the render, whose own set_value([{}]) must go through.
        test_editor.set_value.side_effect = set_error
        if editor_error is not None:

            def failing_set_from_dict(editor, data):
                raise editor_error

            monkeypatch.setattr(page.YamlEditor, "set_from_dict", failing_set_from_dict)
        [deferred] = [
            c.args[1] for c in page_ui.timer.call_args_list if c.kwargs.get("once")
        ]
        deferred()
        return SimpleNamespace(
            label=page_ui.label,
            notify=page_ui.notify,
            opened=[] if without_open_test else test_editor.open_test.call_args_list,
            run_javascript=page_ui.run_javascript,
            test_editor=test_editor,
        )

    return click


def _warning(text):
    return call(text, type="warning", position="top-right")


def _error(text):
    return call(text, type="negative", position="top-right")


def _success(test_number):
    return call(
        f"Loaded config from topology: server (server) → Test #{test_number}",
        type="positive",
        position="top",
    )


def test_an_index_past_the_last_test_warns_and_opens_the_last_test(topology_click):
    """Index 5 of a two-test config: a warning names Test #6, then Test #2 opens."""
    shown = topology_click(TWO_TESTS, "5")

    assert shown.notify.call_args_list == [
        _warning(f"No Test #6 in {CONFIG_PATH}: showing Test #2"),
        _success(2),
    ]
    assert shown.opened == [call(1)]


@pytest.mark.parametrize("test_index", ["-1", "-5"])
def test_a_negative_index_warns_and_opens_the_first_test(topology_click, test_index):
    """A negative index names no test, though Python would read it from the end.

    The warning quotes it as given, since no test number stands for it.
    """
    shown = topology_click(TWO_TESTS, test_index)

    assert shown.notify.call_args_list == [
        _warning(f"No test '{test_index}' in {CONFIG_PATH}: showing Test #1"),
        _success(1),
    ]
    assert shown.opened == [call(0)]


def test_an_index_that_is_not_a_number_warns_and_opens_the_first_test(
    topology_click,
):
    """An index that is not a number names no test: a warning, then Test #1."""
    shown = topology_click(TWO_TESTS, "second")

    assert shown.notify.call_args_list == [
        _warning(f"No test 'second' in {CONFIG_PATH}: showing Test #1"),
        _success(1),
    ]
    assert shown.opened == [call(0)]


@pytest.mark.parametrize(
    "config, test_index",
    [
        ({"tests": []}, "0"),
        ({"tests": []}, "5"),
        ({}, "-1"),
        ({"tests": {"0": {"name": "keyed"}}}, "0"),
        ({"tests": ["junk", None]}, "1"),
    ],
    ids=["empty-0", "empty-5", "missing", "dict-shaped", "no-dict-entry"],
)
def test_a_config_without_tests_warns_once_and_opens_nothing(
    topology_click, config, test_index
):
    """A config with no test the forms can show: one warning, nothing opened.

    The test editor is emptied, with no panel to open, whatever shape the
    missing tests take.  No test panel opens, the browser is not asked to
    scroll to one and no success toast names a test.
    """
    shown = topology_click(config, test_index)

    assert shown.notify.call_args_list == [
        _warning(f"No test to open in {CONFIG_PATH}: it has no tests")
    ]
    assert shown.test_editor.set_value.call_args == call([], open_index=None)
    assert all(
        c.kwargs.get("open_index") is None
        for c in shown.test_editor.set_value.call_args_list
    )
    assert shown.opened == []
    shown.run_javascript.assert_not_called()


@pytest.mark.parametrize(
    "config, test_index, failure",
    [
        (TWO_TESTS, "5", {"open_error": ValueError("x")}),
        ({"tests": ["junk", None]}, "1", {"set_error": ValueError("x")}),
    ],
    ids=["past-the-end-open-fails", "no-tests-forms-fail"],
)
def test_a_load_that_fails_shows_only_its_error(
    topology_click, config, test_index, failure
):
    """A warning names a test the page shows, so a failed load sends none.

    When opening the clamped test's panel, or filling the forms, raises, the
    error toast is the only one: no warning names a test the page never
    shows, or a config the forms never took.
    """
    shown = topology_click(config, test_index, **failure)

    assert shown.notify.call_args_list == [_error("Error loading config: x")]


def test_a_config_without_tests_whose_yaml_editor_fails_shows_only_its_error(
    topology_click,
):
    """The no-tests warning waits for the YAML editor, not only for the forms.

    The forms take the config, then filling the YAML tab raises: the error
    toast is the only one, with no warning about a config the page never
    showed whole.
    """
    shown = topology_click({"tests": []}, "0", editor_error=ValueError("x"))

    assert shown.notify.call_args_list == [_error("Error loading config: x")]


@pytest.mark.parametrize(
    "no_panel, opened",
    [
        ({"panel_opens": False}, [call(1)]),
        ({"without_open_test": True}, []),
    ],
    ids=["open-test-opens-nothing", "no-open-test"],
)
def test_the_missing_test_warning_does_not_wait_for_a_panel_to_open(
    topology_click, no_panel, opened
):
    """An index past the end warns although no test panel opened.

    The warning is sent after the attempt to open the clamped test's panel,
    whether ``open_test`` opened nothing or the test editor has none.
    """
    shown = topology_click(TWO_TESTS, "5", **no_panel)

    assert shown.notify.call_args_list == [
        _warning(f"No Test #6 in {CONFIG_PATH}: showing Test #2"),
        _success(2),
    ]
    assert shown.opened == opened


def test_the_missing_test_warning_is_sent_when_the_test_editor_failed_to_build(
    topology_click,
):
    """An index past the end warns although the page has no Test editor.

    Building the Test editor raises and the error boundary keeps the page, so
    the form panels hold no test editor and no test panel can open: the
    warning and the success toast are sent all the same.
    """
    shown = topology_click(TWO_TESTS, "5", without_test_editor=True)

    assert shown.notify.call_args_list == [
        _warning(f"No Test #6 in {CONFIG_PATH}: showing Test #2"),
        _success(2),
    ]
    assert call("Test Config: Error") in shown.label.call_args_list


@pytest.mark.parametrize(
    "test_index, toasts, opened",
    [
        ("1", [_success(2)], [call(1)]),
        (
            "2",
            [_warning(f"No Test #3 in {CONFIG_PATH}: showing Test #2"), _success(2)],
            [call(1)],
        ),
    ],
    ids=["second-pair", "past-the-end"],
)
def test_an_entry_that_is_not_a_dict_is_not_counted_as_a_test(
    topology_click, test_index, toasts, opened
):
    """The index counts only the dict entries, as the test editor shows them.

    The editor drops ``junk``, so its tests are first pair and second pair:
    index 1 is second pair and opens without a warning, and index 2 names no
    test.
    """
    shown = topology_click({"tests": ["junk", *TWO_TESTS["tests"]]}, test_index)

    assert shown.notify.call_args_list == toasts
    assert shown.opened == opened


def test_an_index_that_names_a_test_opens_it_without_a_warning(topology_click):
    """Index 1 of a two-test config opens Test #2 with only the success toast."""
    shown = topology_click(TWO_TESTS, "1")

    assert shown.notify.call_args_list == [_success(2)]
    assert shown.opened == [call(1)]

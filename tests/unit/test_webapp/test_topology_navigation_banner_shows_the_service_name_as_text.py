"""The "Navigated from Topology" banner shows the clicked service's name as text.

After a topology click, the Config Builder sends the browser one script that
scrolls to the service and shows a banner naming it.  The banner's markup is
fixed text with an empty slot for the name, and the name goes into that slot
as text, from a JSON string literal: markup in a name shows as written, a
quote in it does not end a string of the script, and a plain name shows
without JSON's quotes.

The same load uses the config path, the service id and the service name as
the topology page stored them: they are never URL-encoded on the way, so
none is decoded, and a ``%41`` in one reaches the load and the success toast
as ``%41``.

The page is rendered with NiceGUI's ``ui`` replaced by one mock, so the script
is the argument of its one ``run_javascript`` call; the form widgets are
mocks, and the deferred topology load is called by hand.
"""

import importlib
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

CONFIG_PATH = "experiment-config/base/one_test.yaml"
ONE_TEST = {"tests": [{"name": "pair", "services": {"server": {"timeout": 5}}}]}
# The form widgets the Config Builder imports when it renders, by defining
# module: each package re-exports a function named like its module, so a
# dotted patch target would resolve to the function.
FORM_PARTS = (
    ("panther.webapp.components.forms.config_form_panel", "config_form_panel"),
    ("panther.webapp.components.status.error_boundary", "error_boundary"),
)


@pytest.fixture
def navigation_script(monkeypatch, connect_browser):
    """Return a function that runs one topology load and returns its script.

    The function takes the service name and, as keywords, the config path and
    the service id the topology page stored.  Its ``config_service`` and
    ``page_ui`` attributes are the mocks the page used.
    """
    # Imported here, not at file top, so the page and its helpers are the
    # modules now in sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.config_builder")
    notifications = importlib.import_module(
        "panther.webapp.components.status.notifications"
    )
    editor_module = importlib.import_module(
        "panther.webapp.components.forms.yaml_editor"
    )
    test_list_module = importlib.import_module(
        "panther.webapp.components.forms.test_list_editor"
    )
    page_ui = MagicMock()
    service = MagicMock()
    service.list_configs.return_value = []
    service.get_default_yaml.return_value = "tests: []\n"
    service.load_config.return_value = ONE_TEST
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
    for module, name in FORM_PARTS:
        monkeypatch.setattr(importlib.import_module(module), name, MagicMock())
    monkeypatch.setattr(test_list_module, "TestListEditor", MagicMock)

    def run(service_name, *, config_path=CONFIG_PATH, service_id="server"):
        storage["topology_nav"] = {
            "timestamp": time.time(),
            "source": "topology",
            "config_path": config_path,
            "test_index": 0,
            "service_id": service_id,
            "service_name": service_name,
        }
        page.content()
        [deferred] = [
            c.args[1] for c in page_ui.timer.call_args_list if c.kwargs.get("once")
        ]
        deferred()
        [script] = [c.args[0] for c in page_ui.run_javascript.call_args_list]
        return script

    run.config_service = service
    run.page_ui = page_ui
    return run


def _banner_markup_line(script):
    [line] = [line for line in script.splitlines() if "navInfo.innerHTML" in line]
    return line


def test_markup_and_a_quote_in_a_service_name_go_into_the_banner_as_text(
    navigation_script,
):
    """The banner's markup holds no part of the name; its slot gets the name as text.

    The name reaches the banner only through ``textContent``, from a JSON
    string literal, so ``<i>`` shows as written and the quote ends no string
    of the script.
    """
    name = "a'b<i>x</i>"

    script = navigation_script(name)

    markup = _banner_markup_line(script)
    assert name not in markup
    assert json.dumps(name) not in markup
    assert 'class="panther-nav-service"' in markup
    assert ".textContent = " + json.dumps(name) + ";" in script


def test_a_plain_service_name_shows_without_json_quotes(navigation_script):
    """The banner's markup no longer holds the name as a quoted JSON string."""
    script = navigation_script("server")

    markup = _banner_markup_line(script)
    assert '"server"' not in markup
    assert "Navigated from Topology" in markup
    assert '.textContent = "server";' in script


def test_names_and_the_path_from_the_topology_page_are_used_as_written(
    navigation_script,
):
    """A ``%41`` in the path, the id or the name is not decoded to ``A``.

    The topology page stores the three values undecoded, so the load reads
    the path as stored and the success toast names the service as stored.
    """
    config_path = "experiment-config/base/cfg%41.yaml"

    script = navigation_script("Srv %41", config_path=config_path, service_id="srv%41")

    navigation_script.config_service.load_config.assert_called_once_with(config_path)
    toasts = [
        call.args[0]
        for call in navigation_script.page_ui.notify.call_args_list
        if call.kwargs.get("type") == "positive"
    ]
    assert toasts == ["Loaded config from topology: Srv %41 (srv%41) → Test #1"]
    assert '.textContent = "Srv %41";' in script

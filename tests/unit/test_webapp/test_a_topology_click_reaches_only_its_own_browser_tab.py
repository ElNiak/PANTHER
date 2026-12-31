"""A click on a topology node opens its config only in the tab that clicked.

The topology page leaves the clicked service for the Config Builder page that
the click opens.  The page of another browser, or of another tab, must not
take it, the page that takes it takes it once, and one from a click whose page
never opened is ignored after two minutes.  A page that no click opened stays
fresh, and a connection that drops does not lose the click.

Each test clicks a node of the rendered chart and renders the real Config
Builder page, both as NiceGUI clients of a named browser tab, then connects the
browser and runs the page's deferred load.  No browser runs: that a tab keeps
its id from one page to the next is NiceGUI's part.
"""

import importlib
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

CONFIG_PATH = "configs/pair.yaml"
CONFIG = {
    "tests": [
        {
            "name": "T1",
            "network_environment": {"type": "docker_compose"},
            "services": {
                "srv": {
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                }
            },
        }
    ]
}
# The address that a click opens, and the one of the menu.
CLICKED = "/config?config_path=configs%2Fpair.yaml&service_id=srv&source=topology"
MENU = "/config"
OPENED = "Loaded config from topology: srv (srv) → Test #1"


@pytest.fixture
def tabs(render_client, connect_browser, monkeypatch):
    """Return the two pages as functions of a browser tab's id.

    ``click`` clicks the only node of the tab's topology page.  ``open_config``
    opens the tab's Config Builder at an address and returns the config files it
    loaded and its toasts.  ``connects`` has an item for each connect of the
    browser: False for a connection that is down again before the page's handler
    runs.  ``log`` is the page's logger.
    """
    # Imported here, not at file top, so that these are the modules now in
    # sys.modules even after a test that reloads panther.
    from nicegui import ui

    renderer_module = importlib.import_module(
        "panther.webapp.components.topology.topology_renderer"
    )
    service_module = importlib.import_module("panther.webapp.services.topology_service")
    page = importlib.import_module("panther.webapp.pages.config_builder")
    loaded, toasts, log = [], [], MagicMock()

    def load_config(self, path):
        loaded.append(path)
        return CONFIG

    monkeypatch.setattr(ui, "run_javascript", lambda code: None)
    monkeypatch.setattr(ui, "notify", lambda message, **options: toasts.append(message))
    monkeypatch.setattr(page.ConfigService, "load_config", load_config)
    monkeypatch.setattr(page, "logger", log)

    def click(tab_id):
        with render_client("/topology", tab_id=tab_id) as client:
            renderer = renderer_module.TopologyRenderer()
            # An empty list reads as a failed discovery: no plugin is looked up.
            renderer.topology_service = service_module.TopologyService(
                plugin_service=SimpleNamespace(list_plugins=lambda: [])
            )
            renderer.render(CONFIG, CONFIG_PATH)
            [chart] = [
                e for e in client.layout.descendants() if isinstance(e, ui.echart)
            ]
            [node] = chart.options["series"][0]["nodes"]
            [listener] = [
                listener
                for listener in chart._event_listeners.values()
                if listener.type == "chart:click"
            ]
            event = {"dataType": "node", "name": node["name"], "data": node}
            client.handle_event(
                {
                    "id": chart.id,
                    "listener_id": listener.id,
                    "args": [json.dumps(event)],
                }
            )
        # The handler turns an exception into a toast.
        assert toasts == []

    def open_config(tab_id, address=CLICKED, *, connects=(True,)):
        loaded.clear()
        toasts.clear()
        deferred = []

        def timer(_interval, callback, *, once=False):
            if once:
                deferred.append(callback)

        with render_client(address, tab_id=tab_id) as client:
            with monkeypatch.context() as patch:
                patch.setattr(ui, "timer", timer)
                page.content()
                for stays in connects:
                    client.tab_id = tab_id if stays else None
                    connect_browser(client)
            for callback in deferred:
                callback()
        return list(loaded), list(toasts)

    return SimpleNamespace(click=click, open_config=open_config, log=log)


def test_another_tab_does_not_take_a_click(tabs):
    tabs.click("clicking")

    assert tabs.open_config("other") == ([], [])
    assert tabs.open_config("clicking") == ([CONFIG_PATH], [OPENED])


def test_two_tabs_that_click_each_get_their_own(tabs):
    tabs.click("first")
    tabs.click("second")

    assert tabs.open_config("first") == ([CONFIG_PATH], [OPENED])
    assert tabs.open_config("second") == ([CONFIG_PATH], [OPENED])


def test_a_click_is_taken_once(tabs):
    tabs.click("clicking")
    tabs.open_config("clicking")

    assert tabs.open_config("clicking") == ([], [])


def test_a_click_leaves_nothing_in_the_store_that_every_browser_shares(tabs):
    from nicegui import app

    before = dict(app.storage.general)

    tabs.click("clicking")

    assert dict(app.storage.general) == before


@pytest.mark.parametrize(
    "seconds, opened", [(100, ([CONFIG_PATH], [OPENED])), (140, ([], []))]
)
def test_a_click_whose_page_never_opened_is_ignored_after_a_while(
    tabs, monkeypatch, seconds, opened
):
    """A page that is slow to open still gets its click, for two minutes."""
    tabs.click("clicking")
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + seconds)

    assert tabs.open_config("clicking") == opened


def test_a_connection_that_drops_does_not_lose_the_click(tabs):
    tabs.click("clicking")

    assert tabs.open_config("clicking", connects=(False, True)) == (
        [CONFIG_PATH],
        [OPENED],
    )
    assert tabs.log.warning.mock_calls == []


def test_a_second_connect_does_not_open_the_config_again(tabs):
    tabs.click("clicking")

    assert tabs.open_config("clicking", connects=(True, True)) == (
        [CONFIG_PATH],
        [OPENED],
    )


def test_a_page_from_the_menu_stays_fresh_after_a_click_left_early(tabs):
    """The click's own page was left before its browser had connected."""
    tabs.click("clicking")

    assert tabs.open_config("clicking", connects=()) == ([], [])
    assert tabs.open_config("clicking", MENU) == ([], [])


def test_the_clicks_address_opens_nothing_without_a_click(tabs):
    """The address alone, in a bookmark or a link, loads no file."""
    assert tabs.open_config("clicking", CLICKED) == ([], [])

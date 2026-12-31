"""A click on a topology node opens the service whose key the node carries.

YAML reads the key ``1:`` as an integer and ``'1':`` as text, and one test can
hold both.  A click on either node must open that service in the Config
Builder.  A name written as null falls back to the service's key.

A test here clicks a node of the rendered chart, renders the real Config
Builder page with that hand-off, runs its deferred load and reads the one
script it sends the browser.  The row that script takes is looked up among the
rows the page's forms show, as the browser's ``querySelectorAll`` would find
it: no browser runs, so the scrolling and the edit window are not seen.
"""

import importlib
import json
import re
from types import SimpleNamespace

import pytest

CONFIG_PATH = "configs/keys.yaml"
# The script takes a row by its class and by its place among the rows of that
# class; a script that names no place takes the first.
SELECTED_ROW = re.compile(
    r"var exactServiceRow = "
    r"targetExp\.querySelector(?:All)?\((\"[^\"]*\")\)(?:\[(\d+)\])?;"
)
SUCCESS = "Loaded config from topology: "


def _service(implementation, **settings):
    """Return a server; its form row tells it apart by its implementation."""
    return {
        "implementation": {"name": implementation, "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        **settings,
    }


def _config(*services_of_tests):
    return {
        "tests": [
            {
                "name": f"T{number}",
                "network_environment": {"type": "docker_compose"},
                "services": services,
            }
            for number, services in enumerate(services_of_tests, 1)
        ]
    }


@pytest.fixture
def open_from_topology(render_client, connect_browser, monkeypatch):
    """Return a function that clicks a node and reports what the page opens.

    It takes the config, the test's position (None for the overview) and the
    node's key, and returns the hand-off, the text of the form row that the
    page's script takes, the script and the toast.
    """
    # Imported here, not at file top, so that these are the modules now in
    # sys.modules even after a test that reloads panther.
    from nicegui import app, ui

    renderer_module = importlib.import_module(
        "panther.webapp.components.topology.topology_renderer"
    )
    service_module = importlib.import_module("panther.webapp.services.topology_service")
    page = importlib.import_module("panther.webapp.pages.config_builder")

    scripts, toasts, timers = [], [], []
    monkeypatch.setattr(ui, "run_javascript", scripts.append)
    monkeypatch.setattr(ui, "notify", lambda message, **options: toasts.append(message))

    def elements(client, kind):
        return [e for e in client.layout.descendants() if isinstance(e, kind)]

    def click(config, position, key):
        with render_client("/topology", tab_id="clicking") as client:
            renderer = renderer_module.TopologyRenderer()
            # An empty list reads as a failed discovery: no plugin is looked up.
            renderer.topology_service = service_module.TopologyService(
                plugin_service=SimpleNamespace(list_plugins=lambda: [])
            )
            renderer.render(config, CONFIG_PATH)
            if position is not None:
                [toggle] = elements(client, ui.toggle)
                toggle.value = "per_test"
            chart = elements(client, ui.echart)[position or 0]
            [node] = [
                node
                for node in chart.options["series"][0]["nodes"]
                if type(node["id"]) is type(key) and node["id"] == key
            ]
            [listener] = [
                listener
                for listener in chart._event_listeners.values()
                if listener.type == "chart:click"
            ]
            event = {"dataType": "node", "name": str(node["name"]), "data": node}
            client.handle_event(
                {
                    "id": chart.id,
                    "listener_id": listener.id,
                    "args": [json.dumps(event)],
                }
            )
            assert toasts == []
            return dict(app.storage.tab["topology_nav"])

    def open_page(config):
        monkeypatch.setattr(page.ConfigService, "load_config", lambda self, _: config)
        monkeypatch.setattr(page.ConfigService, "list_configs", lambda self: [])
        with render_client("/config?source=topology", tab_id="clicking") as client:
            with monkeypatch.context() as patch:
                patch.setattr(
                    ui, "timer", lambda _, callback, **options: timers.append(callback)
                )
                page.content()
                connect_browser(client)
            timers[-1]()
            # Both handlers turn an exception into a toast.
            assert [text for text in toasts if not text.startswith(SUCCESS)] == []
            script = scripts[-1]
            token, place = SELECTED_ROW.search(script).groups()
            css_class = json.loads(token).removeprefix(".")
            rows = [e for e in elements(client, ui.row) if css_class in e.classes]
            row = rows[int(place or 0)]
            texts = [e.text for e in row.descendants() if isinstance(e, ui.label)]
        return script, " ".join(texts)

    def run(config, position, key):
        hand_off = click(config, position, key)
        script, row_text = open_page(config)
        [toast] = toasts
        toasts.clear()
        return SimpleNamespace(
            hand_off=hand_off, row_text=row_text, script=script, toast=toast
        )

    return run


@pytest.mark.parametrize("position", [None, 0], ids=["overview", "per_test"])
@pytest.mark.parametrize("key", [1, 0])
def test_a_service_whose_key_is_an_integer_opens(open_from_topology, position, key):
    """The hand-off keeps the integer key; the page shows it as text."""
    config = _config({"srv": _service("picoquic"), key: _service("quant")})

    opened = open_from_topology(config, position, key)

    assert opened.hand_off["service_id"] == key
    assert opened.hand_off["service_name"] == str(key)
    assert "'name': 'quant'" in opened.row_text
    assert opened.toast == f"{SUCCESS}{key} ({key}) → Test #1"
    assert f'.textContent = "{key}";' in opened.script


@pytest.mark.parametrize("position", [None, 0], ids=["overview", "per_test"])
def test_a_service_whose_name_is_an_integer_opens(open_from_topology, position):
    config = _config({"srv": _service("picoquic"), "cli": _service("quant", name=7)})

    opened = open_from_topology(config, position, "cli")

    assert opened.hand_off["service_name"] == "7"
    assert "'name': 'quant'" in opened.row_text
    assert opened.toast == f"{SUCCESS}7 (cli) → Test #1"


@pytest.mark.parametrize(
    "keys", [(1, "1"), ("1", 1), ("srv.a", "srv-a"), ("srv", "SRV")]
)
def test_two_keys_whose_rows_share_a_class_each_open_their_own(
    open_from_topology, keys
):
    """A row's class drops the key's type, case and punctuation.

    The page takes the row by its place among those that share the class.
    """
    first, second = keys
    config = _config({first: _service("picoquic"), second: _service("quant")})

    opened = [open_from_topology(config, 0, key).row_text for key in keys]

    assert "'name': 'picoquic'" in opened[0]
    assert "'name': 'quant'" in opened[1]


def test_the_row_is_counted_among_the_services_of_the_clicked_test(open_from_topology):
    """Only the second test holds the two keys whose rows share a class."""
    config = _config(
        {"srv": _service("picoquic")},
        {"srv.a": _service("picoquic"), "srv-a": _service("quant")},
        {"srv": _service("picoquic")},
    )

    opened = open_from_topology(config, 1, "srv-a")

    assert opened.hand_off["test_index"] == "1"
    assert "'name': 'quant'" in opened.row_text


@pytest.mark.parametrize("key, test_index", [("1", "0"), (1, "1")])
def test_the_overview_opens_the_test_that_holds_the_key_itself(
    open_from_topology, key, test_index
):
    """The text "1" of one test is not the integer 1 of another."""
    config = _config({"1": _service("picoquic")}, {1: _service("quant")})

    opened = open_from_topology(config, None, key)

    assert opened.hand_off["test_index"] == test_index
    assert opened.hand_off["service_id"] == key


@pytest.mark.parametrize("position", [None, 0], ids=["overview", "per_test"])
def test_a_null_name_falls_back_to_the_services_key(open_from_topology, position):
    config = _config({"srv": _service("picoquic"), "cli": _service("quant", name=None)})

    opened = open_from_topology(config, position, "cli")

    assert opened.hand_off["service_name"] == "cli"
    assert "'name': 'quant'" in opened.row_text
    assert opened.toast == f"{SUCCESS}cli (cli) → Test #1"

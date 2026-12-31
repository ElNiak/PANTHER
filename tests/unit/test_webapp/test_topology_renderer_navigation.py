"""Unit tests for topology renderer node-click navigation behavior."""

import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from nicegui import app, ui

from panther.webapp.components.topology.topology_renderer import TopologyRenderer
from panther.webapp.services.topology_service import TopologyService

# "srv" is in both tests; "cli_2", which has a name of its own, only in the
# second one.
TWO_TESTS_CONFIG = {
    "tests": [
        {
            "name": "T1",
            "network_environment": {"type": "docker_compose"},
            "services": {
                "srv": {
                    "implementation": {"name": "x", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                },
                "cli_1": {
                    "implementation": {"name": "y", "type": "iut"},
                    "protocol": {"name": "quic", "role": "client", "target": "srv"},
                },
            },
        },
        {
            "name": "T2",
            "network_environment": {"type": "docker_compose"},
            "services": {
                "srv": {
                    "implementation": {"name": "x", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                },
                "cli_2": {
                    "name": "Second Client",
                    "implementation": {"name": "y", "type": "iut"},
                    "protocol": {"name": "quic", "role": "client", "target": "srv"},
                },
            },
        },
    ]
}


def _event_for_node(node_id: str, node_name: str):
    payload = {"data": {"id": node_id, "name": node_name}}
    return SimpleNamespace(args=[payload])


def _setup_js_capture(monkeypatch):
    js_calls = []
    monkeypatch.setattr(
        "panther.webapp.components.topology.topology_renderer.ui.run_javascript",
        lambda js: js_calls.append(js),
    )
    return js_calls


@pytest.fixture
def nav_storage(render_client):
    """Return the store of the browser tab whose topology page the test clicks."""
    with render_client("/topology-click", tab_id="clicking"):
        yield app.storage.tab


def test_click_in_aggregated_mode_stores_first_matching_test(monkeypatch, nav_storage):
    renderer = TopologyRenderer()
    renderer.current_config_path = "experiment-config/base/test.yaml"
    renderer.current_loaded_config = {
        "tests": [
            {"name": "T1", "services": {"svc_a": {}, "svc_b": {}}},
            {"name": "T2", "services": {"svc_a": {}, "svc_c": {}}},
        ]
    }
    renderer.graph_data = {"tests": [{}]}

    js_calls = _setup_js_capture(monkeypatch)

    renderer._on_node_click(
        _event_for_node("svc_a", "svc_a\n×2"),
        is_aggregated=True,
    )

    assert (
        nav_storage["topology_nav"]["config_path"] == "experiment-config/base/test.yaml"
    )
    assert nav_storage["topology_nav"]["test_index"] == "0"
    assert nav_storage["topology_nav"]["service_id"] == "svc_a"
    assert nav_storage["topology_nav"]["service_name"] == "svc_a"
    assert nav_storage["topology_nav"]["source"] == "topology"
    assert js_calls, "Expected client-side navigation JavaScript to be emitted"


def test_click_in_per_test_mode_uses_override_index(monkeypatch, nav_storage):
    renderer = TopologyRenderer()
    renderer.current_config_path = "experiment-config/base/per_test.yaml"
    renderer.current_loaded_config = {
        "tests": [
            {"name": "T1", "services": {"svc_server": {}, "svc_client": {}}},
            {"name": "T2", "services": {"svc_server_2": {}, "svc_client_2": {}}},
        ]
    }
    renderer.graph_data = {"tests": [{}, {}]}
    renderer.current_test_index = 0

    js_calls = _setup_js_capture(monkeypatch)

    renderer._on_node_click(
        _event_for_node("svc_client_2", "svc_client_2"),
        test_index_override=1,
        is_aggregated=False,
    )

    assert nav_storage["topology_nav"]["test_index"] == "1"
    assert nav_storage["topology_nav"]["service_id"] == "svc_client_2"
    assert nav_storage["topology_nav"]["service_name"] == "svc_client_2"
    assert nav_storage["topology_nav"]["source"] == "topology"
    assert js_calls, "Expected client-side navigation JavaScript to be emitted"


def test_click_in_aggregated_mode_defaults_to_test_zero_for_unknown_service(
    monkeypatch, nav_storage
):
    renderer = TopologyRenderer()
    renderer.current_config_path = "experiment-config/base/unknown.yaml"
    renderer.current_loaded_config = {
        "tests": [
            {"name": "T1", "services": {"svc_a": {}}},
            {"name": "T2", "services": {"svc_b": {}}},
        ]
    }
    renderer.graph_data = {"tests": [{}, {}]}

    monkeypatch.setattr(
        "panther.webapp.components.topology.topology_renderer.ui.run_javascript",
        lambda js: None,
    )

    renderer._on_node_click(
        _event_for_node("does_not_exist", "does_not_exist"),
        is_aggregated=True,
    )

    assert nav_storage["topology_nav"]["test_index"] == "0"


def test_navigation_javascript_url_encodes_query_params(monkeypatch, nav_storage):
    renderer = TopologyRenderer()
    renderer.current_config_path = "experiment-config/base/config with spaces.yaml"
    renderer.current_loaded_config = {
        "tests": [{"name": "T1", "services": {"client service": {}}}]
    }
    renderer.graph_data = {"tests": [{}]}
    js_calls = _setup_js_capture(monkeypatch)

    renderer._on_node_click(
        _event_for_node("client service", "Client Service\n×2"),
        is_aggregated=True,
    )

    assert nav_storage["topology_nav"]["service_name"] == "Client Service"
    query_line = next(line for line in js_calls[0].splitlines() if "/config?" in line)
    url = query_line.split('"URL: ')[1].rstrip('";')
    query = parse_qs(urlparse(url).query)
    assert query["config_path"] == ["experiment-config/base/config with spaces.yaml"]
    assert query["service_id"] == ["client service"]
    assert query["service_name"] == ["Client Service"]


def test_click_accepts_dict_style_event_payload(monkeypatch, nav_storage):
    renderer = TopologyRenderer()
    renderer.current_config_path = "experiment-config/base/dict.yaml"
    renderer.current_loaded_config = {
        "tests": [{"name": "T1", "services": {"svc_dict": {}}}]
    }
    renderer.graph_data = {"tests": [{}]}
    _setup_js_capture(monkeypatch)

    renderer._on_node_click(
        SimpleNamespace(args={"data": {"id": "svc_dict", "name": "Dict Service"}}),
        is_aggregated=True,
    )

    assert nav_storage["topology_nav"]["service_id"] == "svc_dict"
    assert nav_storage["topology_nav"]["service_name"] == "Dict Service"


@pytest.fixture
def two_tests_page(render_client, monkeypatch):
    """Render TWO_TESTS_CONFIG and record the scripts and toasts a click starts.

    The page has the client, the scripts, the toasts and the store of its
    browser tab, which is empty when the test starts.
    """
    page = SimpleNamespace(client=None, scripts=_setup_js_capture(monkeypatch))
    page.toasts = []
    monkeypatch.setattr(
        "panther.webapp.components.topology.topology_renderer.ui.notify",
        lambda message, **options: page.toasts.append(message),
    )
    renderer = TopologyRenderer()
    # An empty list reads as a failed discovery, so no node looks a plugin up.
    renderer.topology_service = TopologyService(
        plugin_service=SimpleNamespace(list_plugins=lambda: [])
    )
    with render_client("/topology-click", tab_id="clicking") as client:
        page.client = client
        page.nav_storage = app.storage.tab
        renderer.render(TWO_TESTS_CONFIG, "configs/two.yaml")
        yield page


@pytest.fixture
def renderer_log(caplog, monkeypatch):
    """Record what the renderer logs, from DEBUG up."""
    # Attached to the logger itself, and with the logger switched on: another
    # test may have changed how its parents pass records on, or disabled it.
    logger = logging.getLogger(TopologyRenderer.__module__)
    monkeypatch.setattr(logger, "disabled", False)
    caplog.set_level(logging.DEBUG, logger=logger.name)
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


def _on_page(client, kind):
    """Return the page's elements of a kind, in page order."""
    return [
        element for element in client.layout.descendants() if isinstance(element, kind)
    ]


def _send(client, chart, event_types, event):
    """Send an event to a chart's listeners of some types, as the browser does.

    The browser keeps the keys a listener asked for and sends them as JSON.
    A listener that asked for none would get the whole event, which ECharts
    makes circular, so nothing could be sent: that fails the test.

    Returns:
        How many listeners the event was sent to.
    """
    sent = 0
    for listener in list(chart._event_listeners.values()):
        if listener.type not in event_types:
            continue
        assert listener.args, f"the {listener.type} listener names no argument"
        [keys] = listener.args
        kept = {key: value for key, value in event.items() if key in keys}
        client.handle_event(
            {"id": chart.id, "listener_id": listener.id, "args": [json.dumps(kept)]}
        )
        sent += 1
    return sent


def _click_item(client, chart, data_type, name, data):
    """Click a node or an edge: NiceGUI's chart sends ECharts' click twice.

    It sends it as ``componentClick`` and as ``chart:click``.  The event has
    no ``value``, since the topology sets none.
    """
    event = {
        "type": "click",
        "componentType": "series",
        "componentSubType": "graph",
        "seriesType": "graph",
        "seriesIndex": 0,
        "dataType": data_type,
        "name": name,
        "data": data,
    }
    return _send(client, chart, ("componentClick", "chart:click"), event)


def _click_node(client, chart, service_id):
    """Click a service's node, with the node's data as the chart holds it."""
    [node] = [
        node for node in chart.options["series"][0]["nodes"] if node["id"] == service_id
    ]
    return _click_item(client, chart, "node", node["name"], node)


def _assert_opened(page, test_index, service_id, service_name):
    """Assert that one click opened the Config Builder, once, at a service."""
    assert page.toasts == []
    assert len(page.scripts) == 1
    stored = page.nav_storage["topology_nav"]
    assert stored["config_path"] == "configs/two.yaml"
    assert stored["test_index"] == test_index
    assert stored["service_id"] == service_id
    assert stored["service_name"] == service_name


def _assert_nothing_started(page):
    assert page.scripts == []
    assert "topology_nav" not in page.nav_storage
    # The handler turns an exception into a toast.
    assert page.toasts == []


def test_a_node_click_in_the_overview_opens_the_test_that_has_the_service(
    two_tests_page,
):
    page = two_tests_page
    [chart] = _on_page(page.client, ui.echart)

    assert _click_node(page.client, chart, "cli_2") == 1

    _assert_opened(page, "1", "cli_2", "Second Client")


def test_a_node_click_in_the_overview_opens_the_first_test_of_a_shared_service(
    two_tests_page,
):
    page = two_tests_page
    [chart] = _on_page(page.client, ui.echart)

    assert _click_node(page.client, chart, "srv") == 1

    _assert_opened(page, "0", "srv", "srv")


@pytest.mark.parametrize("position", [0, 1])
def test_a_node_click_in_the_per_test_view_opens_the_charts_own_test(
    two_tests_page, position
):
    page = two_tests_page
    [toggle] = _on_page(page.client, ui.toggle)
    toggle.value = "per_test"
    charts = _on_page(page.client, ui.echart)
    assert len(charts) == 2

    assert _click_node(page.client, charts[position], "srv") == 1

    _assert_opened(page, str(position), "srv", "srv")


def test_an_edge_click_starts_nothing(two_tests_page, renderer_log):
    page = two_tests_page
    [chart] = _on_page(page.client, ui.echart)
    edge = chart.options["series"][0]["links"][0]
    name = f"{edge['source']} > {edge['target']}"
    renderer_log.clear()

    # One listener got the click: a chart that listens to none would pass the
    # rest of this test.
    assert _click_item(page.client, chart, "edge", name, edge) == 1

    _assert_nothing_started(page)
    logger_name = TopologyRenderer.__module__
    logged = [r.getMessage() for r in renderer_log.records if r.name == logger_name]
    assert logged == []


def test_a_plain_dom_click_starts_nothing(two_tests_page):
    page = two_tests_page
    [chart] = _on_page(page.client, ui.echart)
    pointer_event = {"type": "click", "clientX": 10, "clientY": 10, "isTrusted": True}

    # A DOM listener gets every key without asking: the event is not circular.
    for listener in list(chart._event_listeners.values()):
        if listener.type == "click":
            page.client.handle_event(
                {
                    "id": chart.id,
                    "listener_id": listener.id,
                    "args": [json.dumps(pointer_event)],
                }
            )

    _assert_nothing_started(page)


def test_build_echarts_options_preserves_graph_and_applies_scaling():
    renderer = TopologyRenderer()
    test_data = {
        "nodes": [
            {
                "id": "server",
                "name": "server",
                "symbolSize": 40,
                "tooltip": "server",
            },
            {
                "id": "client",
                "name": "client",
                "symbolSize": 50,
                "tooltip": "client",
            },
        ],
        "edges": [
            {
                "source": "client",
                "target": "server",
                "protocol": "quic",
            }
        ],
    }

    options = renderer._build_echarts_options(
        test_data,
        {"node_scale": 1.2, "label_font": 14, "edge_width": 2.5},
    )
    series = options["series"][0]

    assert series["type"] == "graph"
    assert series["layout"] == "force"
    assert series["roam"] is True
    assert series["draggable"] is True
    assert series["nodes"][0]["symbolSize"] == 48
    assert series["nodes"][1]["symbolSize"] == 60
    assert series["links"] == test_data["edges"]
    assert series["label"]["fontSize"] == 14
    assert series["lineStyle"]["width"] == 2.5
    assert series["edgeLabel"]["show"] is True


def test_build_echarts_options_hides_edge_labels_for_dense_graph():
    renderer = TopologyRenderer()
    test_data = {
        "nodes": [{"id": "server", "name": "server", "symbolSize": 40}],
        "edges": [{"source": f"client_{idx}", "target": "server"} for idx in range(5)],
    }

    options = renderer._build_echarts_options(
        test_data,
        {"node_scale": 1.0, "label_font": 12, "edge_width": 2.0},
    )

    assert options["series"][0]["edgeLabel"]["show"] is False


@pytest.mark.parametrize("clients, shown", [(4, True), (5, False)])
def test_no_link_overrides_whether_a_graph_shows_its_edge_labels(clients, shown):
    """ECharts reads a link's own label first, so a link must not carry one.

    With it, a graph of five edges drew all five labels.
    """
    protocol = {"name": "quic", "role": "client", "target": "srv"}
    services = {f"cli_{number}": {"protocol": protocol} for number in range(clients)}
    services["srv"] = {"protocol": {"name": "quic", "role": "server"}}
    renderer = TopologyRenderer()
    # An empty list reads as a failed discovery, so no node looks a plugin up.
    topology = TopologyService(plugin_service=SimpleNamespace(list_plugins=lambda: []))
    graph = topology.parse_config_to_graph({"tests": [{"services": services}]})

    for view in (graph["tests"][0], graph["aggregated"]):
        options = renderer._build_echarts_options(view, topology.get_scaling_factors(5))
        [series] = options["series"]
        assert len(series["links"]) == clients
        assert series["edgeLabel"]["show"] is shown
        assert [link for link in series["links"] if "label" in link] == []

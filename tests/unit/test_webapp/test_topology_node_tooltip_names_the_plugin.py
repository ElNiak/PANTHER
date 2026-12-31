"""A topology node's tooltip shows its implementation's plugin, or "Plugin not found".

``TopologyService`` builds each service node's tooltip.  Below the
implementation's name it now shows the description of the plugin of that name,
which ``PluginService.get_plugin_detail`` looks up, or "Plugin not found" when
no discovered plugin has that name.  A plugin whose description is blank shows
"Plugin: (no description)".  While plugin discovery fails, it runs once per
render, not once per node, and every named implementation's tooltip says
"Plugin lookup failed".  Every config value a tooltip shows is HTML-escaped,
and every edge, in a test's view and in the overview, carries a tooltip naming
its two service ids, escaped.  An overview edge's name stays raw.  A missing,
null or empty timeout shows "N/A", a whole number shows in seconds, and any
other timeout as written.  ECharts reads a tooltip string as a template,
so every brace in a tooltip is written as an HTML entity and a template
token in a config value shows as written.  Every tooltip is read from the
graph ``parse_config_to_graph`` returns.
"""

import html
import importlib

import pytest

from panther.plugins.core.structures.plugin_metadata import PluginMetadata


def _config(implementation):
    service = {
        "name": "server",
        "implementation": implementation,
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    }
    return {
        "tests": [
            {
                "network_environment": {"type": "docker_compose"},
                "services": {"s": service},
            }
        ]
    }


def _tooltip_lines(topology_service, implementation):
    graph = topology_service.parse_config_to_graph(_config(implementation))
    (node,) = graph["tests"][0]["nodes"]
    return node["tooltip"].split("<br>")


@pytest.fixture
def modules():
    """Return the topology and plugin service modules now in sys.modules."""
    topology = importlib.import_module("panther.webapp.services.topology_service")
    plugins = importlib.import_module("panther.webapp.services.plugin_service")
    return topology, plugins


@pytest.fixture
def listed_plugins(modules):
    """Return a TopologyService whose plugin service lists two plugins.

    Only the discovery is replaced: ``get_plugin_detail`` is the real lookup.
    """
    topology, plugins = modules

    class _Listed(plugins.PluginService):
        def list_plugins(self):
            return [
                PluginMetadata(
                    name="picoquic",
                    type="iut",
                    description="PicoQUIC - Minimalist <QUIC> implementation ",
                ),
                PluginMetadata(name="quant", type="iut", description="Quant"),
                PluginMetadata(name="blank", type="iut", description=" \n "),
            ]

    return topology.TopologyService(plugin_service=_Listed())


def test_a_known_implementation_shows_its_plugins_description(listed_plugins):
    """The line after the implementation's name is the plugin's description."""
    lines = _tooltip_lines(listed_plugins, {"name": "picoquic", "type": "iut"})

    position = lines.index("Implementation: picoquic")
    assert lines[position + 1] == (
        "Plugin: PicoQUIC - Minimalist &lt;QUIC&gt; implementation"
    )


def test_an_unknown_implementation_shows_plugin_not_found(listed_plugins):
    """No discovered plugin of that name: the tooltip says "Plugin not found"."""
    lines = _tooltip_lines(listed_plugins, {"name": "no_such_quic", "type": "iut"})

    position = lines.index("Implementation: no_such_quic")
    assert lines[position + 1] == "Plugin not found"


def test_a_service_without_an_implementation_name_shows_plugin_not_found(
    listed_plugins,
):
    """A service whose implementation names nothing has no plugin to show."""
    lines = _tooltip_lines(listed_plugins, {"type": "iut"})

    position = lines.index("Implementation: N/A")
    assert lines[position + 1] == "Plugin not found"


def test_a_plugin_with_a_blank_description_shows_no_bare_plugin_line(
    listed_plugins,
):
    """A found plugin whose description is blank says it has no description."""
    lines = _tooltip_lines(listed_plugins, {"name": "blank", "type": "iut"})

    position = lines.index("Implementation: blank")
    assert lines[position + 1] == "Plugin: (no description)"


def test_a_failing_discovery_runs_once_per_render_and_says_the_lookup_failed(
    modules, monkeypatch
):
    """Five services in each of three tests: one discovery, fifteen failed lookups.

    A fresh ``PluginService`` (nothing cached) is given a plugin manager whose
    discovery raises, as when a plugin module has an import error.
    """
    topology, plugins = modules
    discoveries = []

    class _FailingManager:
        def discover_plugins(self):
            discoveries.append(1)
            raise ImportError("a plugin module does not import")

    monkeypatch.setattr(
        importlib.import_module("panther.plugins.plugin_manager"),
        "PluginManager",
        _FailingManager,
    )
    service = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    }
    config = {
        "tests": [
            {"services": {f"s{i}": dict(service, name=f"s{i}") for i in range(5)}}
            for _ in range(3)
        ]
    }

    graph = topology.TopologyService(
        plugin_service=plugins.PluginService()
    ).parse_config_to_graph(config)

    plugin_lines = [
        node["tooltip"].split("<br>")[3]
        for test in graph["tests"]
        for node in test["nodes"]
    ]
    assert plugin_lines == ["Plugin lookup failed"] * 15
    assert len(discoveries) == 1


def test_every_topology_service_shares_one_plugin_service(modules):
    """Without an injected service, every TopologyService uses the same one.

    The shared service keeps the plugins after its first discovery, so a
    second topology view does not run the discovery again.
    """
    topology, plugins = modules

    first = topology.TopologyService()
    second = topology.TopologyService()

    assert isinstance(first.plugin_service, plugins.PluginService)
    assert first.plugin_service is second.plugin_service


def test_markup_in_a_config_value_shows_as_text_in_the_tooltips(listed_plugins):
    """Every config value a tooltip shows is escaped; the node's name stays raw.

    ECharts renders a tooltip as HTML, so markup in a service's name, its
    implementation, protocol, role, timeout or target shows as text.  The
    node's own name, which the node's label draws as canvas text, is left as
    it is, and a value that is not a string still shows.  The overview edge's
    name keeps its protocol raw (only a click reads it, as text), and the
    edge's tooltip for the plain ids "c" and "s" shows "c > s", the text
    ECharts shows for an edge with no tooltip.
    """
    server = {
        "name": "<img src=x>",
        "implementation": {"name": "<i>impl</i>", "type": "<u>iut</u>"},
        "protocol": {
            "name": "<b>q</b>",
            "version": 1,
            "role": "<s>server</s>",
            "target": "<b>t</b>",
        },
        "timeout": "<em>30</em>",
    }
    client = {
        "name": "client",
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "<b>q</b>", "role": "client", "target": "s"},
        "timeout": 30,
    }
    config = {
        "tests": [
            {
                "network_environment": {"type": "docker_compose"},
                "services": {"s": server, "c": client},
            }
        ]
    }

    graph = listed_plugins.parse_config_to_graph(config)

    nodes = {node["id"]: node for node in graph["tests"][0]["nodes"]}
    lines = nodes["s"]["tooltip"].split("<br>")
    assert lines[:3] == [
        "<b>&lt;img src=x&gt;</b>",
        "Type: &lt;u&gt;iut&lt;/u&gt;",
        "Implementation: &lt;i&gt;impl&lt;/i&gt;",
    ]
    assert lines[4:7] == [
        "Protocol: &lt;b&gt;q&lt;/b&gt; 1",
        "Role: &lt;s&gt;server&lt;/s&gt;",
        "Timeout: &lt;em&gt;30&lt;/em&gt;",
    ]
    assert lines[-1] == "→ Target: &lt;b&gt;t&lt;/b&gt;"
    assert "Timeout: 30s" in nodes["c"]["tooltip"].split("<br>")
    assert nodes["s"]["name"] == "<img src=x>"
    (test_edge,) = graph["tests"][0]["edges"]
    (overview_edge,) = graph["aggregated"]["edges"]
    assert overview_edge["name"] == "<b>q</b> ×1"
    assert test_edge["tooltip"] == overview_edge["tooltip"] == "c &gt; s"


def test_markup_in_a_service_id_shows_as_text_in_every_edge_tooltip(listed_plugins):
    """An edge's tooltip names its source and target ids, escaped, in both views.

    ECharts shows an edge's tooltip as HTML.  Without one it would show its
    own "<source> > <target>" from the raw ids, so markup in a service id
    would render; the edge's tooltip shows the same text with the markup
    escaped, in the test's view and in the overview.
    """
    config = {
        "tests": [
            {
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "<i>srv</i>": {
                        "name": "server",
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {"name": "quic", "role": "server"},
                    },
                    "<u>cli</u>": {
                        "name": "client",
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "role": "client",
                            "target": "<i>srv</i>",
                        },
                    },
                },
            }
        ]
    }

    graph = listed_plugins.parse_config_to_graph(config)

    escaped = "&lt;u&gt;cli&lt;/u&gt; &gt; &lt;i&gt;srv&lt;/i&gt;"
    (test_edge,) = graph["tests"][0]["edges"]
    (overview_edge,) = graph["aggregated"]["edges"]
    assert (test_edge["source"], test_edge["target"]) == ("<u>cli</u>", "<i>srv</i>")
    assert test_edge["tooltip"] == escaped
    assert overview_edge["tooltip"] == escaped


def test_a_shipped_implementation_shows_its_discovered_plugins_description(modules):
    """Through real plugin discovery, picoquic's node shows picoquic's plugin."""
    topology, plugins = modules
    detail = plugins.PluginService().get_plugin_detail("picoquic")
    assert detail is not None and detail.description.strip()

    lines = _tooltip_lines(topology.TopologyService(), {"name": "picoquic"})

    position = lines.index("Implementation: picoquic")
    assert lines[position + 1] == f"Plugin: {detail.description.strip()}"


def test_a_null_or_absent_timeout_shows_n_a(listed_plugins):
    """A service with no timeout, or a null one, shows "Timeout: N/A".

    A timeout that is set, 0 included, shows in seconds.
    """
    implementation = {"name": "picoquic", "type": "iut"}
    services = {
        "absent": {"implementation": implementation},
        "null": {"implementation": implementation, "timeout": None},
        "zero": {"implementation": implementation, "timeout": 0},
        "thirty": {"implementation": implementation, "timeout": 30},
    }

    graph = listed_plugins.parse_config_to_graph({"tests": [{"services": services}]})

    timeouts = {
        node["id"]: [
            line
            for line in node["tooltip"].split("<br>")
            if line.startswith("Timeout:")
        ]
        for node in graph["tests"][0]["nodes"]
    }
    assert timeouts == {
        "absent": ["Timeout: N/A"],
        "null": ["Timeout: N/A"],
        "zero": ["Timeout: 0s"],
        "thirty": ["Timeout: 30s"],
    }


@pytest.mark.parametrize(
    "timeout, shown",
    [
        ("", "N/A"),
        (" ", "N/A"),
        ("30", "30s"),
        ("30.0", "30.0s"),
        (30.0, "30.0s"),
        ("30s", "30s"),
        ("1m", "1m"),
        ("1e3", "1e3"),
        (30.5, "30.5"),
        (False, "False"),
        (["30"], "[&#x27;30&#x27;]"),
    ],
)
def test_only_a_timeout_that_a_config_reads_as_a_whole_number_gets_a_unit(
    listed_plugins, timeout, shown
):
    """The unit follows what ``ServiceConfig`` reads for its own timeout.

    So the text "30.0" gets one, and "1e3", which a run refuses, does not.
    """
    services = {"s": {"timeout": timeout}}

    graph = listed_plugins.parse_config_to_graph({"tests": [{"services": services}]})

    [node] = graph["tests"][0]["nodes"]
    assert f"Timeout: {shown}" in node["tooltip"].split("<br>")


def test_template_tokens_in_a_config_value_show_as_written(listed_plugins):
    """No tooltip holds a brace, so ECharts substitutes nothing into it.

    ECharts reads a tooltip string as a template: ``{a}``, ``{b}`` and
    ``{c}`` become the series name, the item's name and its value.  Every
    brace is written as an HTML entity instead, in node and edge tooltips, in
    a test's view and in the overview, and the edge's tooltip reads as the two
    ids once its entities are read.
    """
    services = {
        "srv{b}$'": {
            "name": "{c}",
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "server"},
        },
        "cli{a}": {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "client", "target": "srv{b}$'"},
        },
    }

    graph = listed_plugins.parse_config_to_graph({"tests": [{"services": services}]})

    views = (graph["tests"][0], graph["aggregated"])
    tooltips = [item["tooltip"] for view in views for item in view["nodes"]] + [
        item["tooltip"] for view in views for item in view["edges"]
    ]
    assert len(tooltips) == 6
    assert [tip for tip in tooltips if "{" in tip or "}" in tip] == []
    for view in views:
        (edge,) = view["edges"]
        assert html.unescape(edge["tooltip"]) == "cli{a} > srv{b}$'"
    nodes = {node["id"]: node for node in graph["tests"][0]["nodes"]}
    assert html.unescape(nodes["srv{b}$'"]["tooltip"]).split("<br>")[0] == (
        "<b>{c}</b>"
    )

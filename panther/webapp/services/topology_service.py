"""Topology Service: turns an experiment config into the topology view's graph data."""

import copy
import html
import logging
from typing import Any, Dict, List

from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.config.core.models.service import ServiceConfig
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    NetworkConfig as ShadowNetworkConfig,
)
from panther.webapp.services.plugin_service import PluginService

logger = logging.getLogger(__name__)

# One plugin service for every topology view: it keeps the discovered plugins
# after the first successful discovery, so a node's tooltip does not rerun it.
# It keeps the first plugins it discovers for the whole process; a test that
# patches discovery injects its own PluginService.
_shared_plugin_service = PluginService()


def _as_tooltip_template_text(markup: str) -> str:
    """Return tooltip markup with each brace written as an HTML entity.

    ECharts turns an item's tooltip string into that item's tooltip template
    and replaces ``{a}``, ``{b}``, ``{c}`` and their indexed forms in it with
    the series name, the item's name and its value.  With every brace written
    as ``&#123;`` or ``&#125;`` no token is left to replace, so a brace or a
    ``$`` in a config value shows as written; the browser reads the entities
    as braces.

    Args:
        markup: The tooltip's HTML, with every config value already escaped.

    Returns:
        The same HTML with no ``{`` or ``}`` left in it.
    """
    return markup.replace("{", "&#123;").replace("}", "&#125;")


def _as_milliseconds_text(value: Any) -> str:
    """Return a Shadow latency or jitter as the network summary shows it.

    The shadow_ns schema's int field reads a bare int, or a whole-number
    float such as 25.0 strictly between -2**63 and 2**63, as that many
    milliseconds, so either is shown as "<n> ms" (25.0 as "25 ms").  Any
    other value is shown as written; a float as Python writes it (a YAML
    1.0e+20 as "1e+20").  A run loads some of them too: a string or bytes
    pydantic reads as a whole number (such as "25", "25.0", "1_000" or
    b"25", as 25, 25, 1000 and 25).  It refuses the others, such as a bool,
    a float with a fraction, a whole-number float at or beyond -2**63 or
    2**63 (such as 1e20), a string in exponent form (YAML reads
    ``latency: 1e20`` as the text "1e20"), a string such as "20ms" or "25.",
    null, inf and nan.

    Args:
        value: The latency or jitter, as the config holds it.

    Returns:
        The value as text.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value} ms"
    if isinstance(value, float) and value.is_integer() and -(2**63) < value < 2**63:
        return f"{int(value)} ms"
    return str(value)


def _as_count_text(count: int, noun: str) -> str:
    """Return a count with its noun, singular for exactly one.

    Args:
        count: How many there are.
        noun: The singular noun, such as "node".

    Returns:
        "1 node" for one, "<count> nodes" for any other count.
    """
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _as_timeout_text(timeout: Any) -> str:
    """Return a service's timeout as its tooltip shows it.

    A timeout that ``ServiceConfig``'s own ``timeout`` field reads as a whole
    number is one of seconds, and its unit follows it as it is written: 30 as
    "30s", the text "30.0" as "30.0s".  The field's check of the range comes
    later, so 0, which a run refuses, shows as "0s".  The field logs a value
    it does not read at ERROR, as it does when a config loads.

    Args:
        timeout: The timeout, as the config holds it.

    Returns:
        "N/A" for null and for text that is empty or blank, "<timeout>s" for a
        whole number, and any other value as written.
    """
    if timeout is None or (isinstance(timeout, str) and not timeout.strip()):
        return "N/A"
    try:
        ServiceConfig.validate_timeout(timeout)
    except ValueError:
        return str(timeout)
    return f"{timeout}s"


def _entry_for(table: Dict[str, str], value: Any, default: Any) -> Any:
    """Return a table's entry for a config value, or a default.

    Args:
        table: The table, by text.
        value: The value as the config holds it.  A list or a mapping has no
            hash and cannot be looked up, so only text is.
        default: What to return for a value that the table does not hold.

    Returns:
        The table's entry for the text, or ``default``.
    """
    return table.get(value, default) if isinstance(value, str) else default


def _with_empty_sections(service_id: Any, service_data: Any) -> Dict[str, Any]:
    """Return a service's settings with each null section as an empty one.

    YAML reads a key without a value as null.  A null service, and a null
    ``implementation``, ``protocol`` or ``ports`` in one, reads as an empty
    one, as a missing one does, and a null ``name`` as the service's id.

    Args:
        service_id: The service's key in the test's ``services``.
        service_data: The service's settings, as the config holds them.

    Returns:
        A new mapping that always has these four keys.
    """
    data = service_data or {}
    name = data.get("name")
    return {
        **data,
        "name": service_id if name is None else name,
        "implementation": data.get("implementation") or {},
        "protocol": data.get("protocol") or {},
        "ports": data.get("ports") or [],
    }


class TopologyService:
    """Service to convert experiment configuration to graph topology model."""

    def __init__(self, plugin_service: PluginService | None = None):
        """Create the service.

        Args:
            plugin_service: Where a node's tooltip looks up its
                implementation's plugin; one process-wide ``PluginService``
                when omitted.
        """
        self.plugin_service = (
            plugin_service if plugin_service is not None else _shared_plugin_service
        )

    # Color coding for different service types
    NODE_COLORS = {
        "IUT": "#22c55e",  # Green
        "TESTERS": "#3b82f6",  # Blue
        "default": "#6b7280",  # Grey
    }

    # Symbol codes for ECharts
    NODE_SHAPES = {"server": "circle", "client": "roundRect"}

    SERVICE_CATEGORIES = {
        "iut": "IUT",
        "IUT": "IUT",
        "testers": "TESTERS",
        "TESTERS": "TESTERS",
        "tester": "TESTERS",
        "TESTER": "TESTERS",
    }

    def parse_config_to_graph(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """Parse full experiment config into complete graph data structure.

        Returns structure compatible with ECharts graph series:
        {
            "tests": [
                {
                    "name": "Test name",
                    "nodes": [...],
                    "edges": [...],
                    "group": {...},
                    ...
                },
                ...
            ],
            "aggregated": {
                "nodes": [...],
                "edges": [...],
                ...
            }
        }

        Each test carries one network ``group`` (``_create_network_group``);
        the aggregated view has none.

        The plugin list behind the nodes' tooltips is fetched once per call
        that has a node, before the first one: ``PluginService.list_plugins`` runs
        synchronously on the caller's thread, which for the topology page is
        the NiceGUI event loop during the page's render.  When the plugin
        service has nothing cached (the first render in a process, or every
        render after a discovery that raised), that call asks the
        ``PluginManager``, which serves its own cache while it is valid
        (``enable_cache``, a TTL and a check for new or modified plugin main
        files).  Once that cache is invalid, the manager scans its plugin
        folders again (see ``PluginService.list_plugins``).  The shared plugin
        service then keeps that first list until the server restarts, so a
        plugin added later has no description in its tooltip until then.  An
        empty list is read as a failed
        discovery (a PANTHER install always ships plugins), so every tooltip
        then says "Plugin lookup failed" and no node looks its plugin up.  A
        discovery that succeeds with no plugins is cached as an empty list,
        so every later render says "Plugin lookup failed" and none retries.
        Otherwise the service holds the plugins and each node's
        ``get_plugin_detail`` reads them without a new discovery.
        """
        tests = config.get("tests", [])
        result = {"tests": [], "aggregated": None}
        has_nodes = any(test.get("services") for test in tests)
        discovery_failed = has_nodes and not self.plugin_service.list_plugins()

        for test_idx, test in enumerate(tests):
            test_graph = self._parse_single_test(
                test, test_idx, discovery_failed=discovery_failed
            )
            result["tests"].append(test_graph)

        # Create aggregated view across all tests
        result["aggregated"] = self._create_aggregated_view(result["tests"])

        return result

    def _create_aggregated_view(
        self, all_tests: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Create aggregated view combining all services across all tests.

        A node's ``execution_envs`` names each execution environment type
        that selects the service in at least one test (``_nodes_wrapped_by``).
        A selected service is not always wrapped at run time (see there).
        """
        unique_services = {}
        unique_connections = {}
        network_environments = set()

        # Collect all unique services and connections
        for test in all_tests:
            network_environments.add(test["network_type"])

            for node in test["nodes"]:
                service_id = node["id"]
                if service_id not in unique_services:
                    unique_services[service_id] = node.copy()
                    unique_services[service_id]["test_count"] = 1
                    unique_services[service_id]["networks"] = {test["network_type"]}
                    unique_services[service_id]["execution_envs"] = set()
                else:
                    unique_services[service_id]["test_count"] += 1
                    unique_services[service_id]["networks"].add(test["network_type"])

            for env in test["execution_environment"]:
                for node in self._nodes_wrapped_by(env, test["nodes"]):
                    unique_services[node["id"]]["execution_envs"].add(
                        env.get("type", "unknown")
                    )

            for edge in test["edges"]:
                # Keyed by the pair, not by joined text: ids "a->b" to "c" and
                # "a" to "b->c" are two connections.
                conn_key = (edge["source"], edge["target"])
                if conn_key not in unique_connections:
                    # A deep copy: the overview sets its own width below, in
                    # its own lineStyle, and the test's edge keeps its width.
                    unique_connections[conn_key] = copy.deepcopy(edge)
                    unique_connections[conn_key]["count"] = 1
                else:
                    unique_connections[conn_key]["count"] += 1

        # Convert sets to lists for JSON serialization
        nodes = list(unique_services.values())
        for node in nodes:
            node["networks"] = sorted(node["networks"])
            node["execution_envs"] = sorted(node["execution_envs"])
            node["name"] = f"{node['name']}\n×{node['test_count']}"

        edges = list(unique_connections.values())
        for edge in edges:
            edge["lineStyle"]["width"] = 1.5 + (edge["count"] * 0.5)
            # Raw: no tooltip shows an edge's name (each edge carries its own
            # escaped tooltip) and a click on the edge starts nothing; a
            # node's name is drawn as canvas text and is not escaped either.
            edge["name"] = f"{edge['protocol']} ×{edge['count']}"

        return {
            "name": "Full Config Overview",
            "nodes": nodes,
            "edges": edges,
            "network_types": sorted(network_environments),
            "total_tests": len(all_tests),
            "unique_services": len(nodes),
            "unique_connections": len(edges),
        }

    @staticmethod
    def _nodes_wrapped_by(
        env: Dict[str, Any], nodes: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Return the nodes of a test that an execution environment selects.

        This repeats the selection an execution environment makes when it is
        set up (``BaseExecutionEnvironment``; only ``IterationsEnvironment``
        sets ``wraps_testers_by_default``): a services list names the
        services the environment selects, testers included; without one,
        ``iterations`` selects every service and every other environment
        selects every service that is not a tester. A tester is decided as
        loading decides it, case-insensitively: a category the view does not
        map, such as ``Testers``, is compared in lower case. As loading does,
        it leaves out a node whose implementation sets the flag the type reads
        (``ExecutionEnvironmentConfig.compatibility_flags``) to false. It is
        the selection only: a selected node is returned even when the run does
        not wrap it, as for ``iterations: 1`` or a service a later listed
        environment wraps instead.
        """
        flag = ExecutionEnvironmentConfig.compatibility_flags.get(env.get("type"))
        if flag is not None:
            nodes = [node for node in nodes if node.get(flag, True)]
        names = env.get("services")
        if isinstance(names, (list, tuple)):
            return [node for node in nodes if node["id"] in names]
        if env.get("type") == "iterations":
            return list(nodes)
        return [node for node in nodes if str(node["category"]).lower() != "testers"]

    def _parse_single_test(
        self, test: Dict[str, Any], test_index: int, discovery_failed: bool = False
    ) -> Dict[str, Any]:
        """Parse a single test case into nodes, edges and its network group.

        A null service, or a null section of one, reads as an empty one
        (``_with_empty_sections``).  ``discovery_failed`` is passed on to each
        node's tooltip.
        """
        services = {
            service_id: _with_empty_sections(service_id, service_data)
            for service_id, service_data in test.get("services", {}).items()
        }
        network_env = test.get("network_environment", {})

        nodes = []
        edges = []

        # Extract service nodes
        for service_id, service_data in services.items():
            node = self._create_node(
                service_id, service_data, discovery_failed=discovery_failed
            )
            nodes.append(node)

        # Extract connections between services
        edges = self._extract_connections(services)

        # Create network group
        group = self._create_network_group(network_env)

        return {
            "name": test.get("name", f"Test {test_index + 1}"),
            "index": test_index,
            "nodes": nodes,
            "edges": edges,
            "group": group,
            "network_type": network_env.get("type", "unknown"),
            "iterations": test.get("iterations", 1),
            "execution_environment": test.get("execution_environment", []),
        }

    def _create_node(
        self,
        service_id: str,
        service_data: Dict[str, Any],
        discovery_failed: bool = False,
    ) -> Dict[str, Any]:
        """Create a graph node from service definition.

        ``discovery_failed`` is passed on to the node's tooltip.
        """
        implementation = service_data.get("implementation", {})
        protocol = service_data.get("protocol", {})

        impl_type = self._normalize_service_category(
            implementation.get("type", "default")
        )
        role = protocol.get("role", "unknown")
        protocol_name = protocol.get("name", "")
        protocol_version = protocol.get("version", "")

        node = {
            "id": service_id,
            "name": service_data.get("name", service_id),
            "category": impl_type,
            "role": role,
            "protocol": protocol_name,
            "protocol_version": protocol_version,
            "timeout": service_data.get("timeout", None),
            "ports": service_data.get("ports", []),
            "has_certificates": service_data.get("generate_new_certificates", False),
            "target": protocol.get("target", None),
            # The flags gdb and gperf read (_nodes_wrapped_by).
            "debug_compatible": implementation.get("debug_compatible", True),
            "gperf_compatible": implementation.get("gperf_compatible", True),
            # ECharts specific properties
            "symbolSize": self._calculate_node_size(service_data),
            "itemStyle": {
                "color": _entry_for(
                    self.NODE_COLORS, impl_type, self.NODE_COLORS["default"]
                )
            },
            "symbol": _entry_for(self.NODE_SHAPES, role, "circle"),
            # Tooltip content
            "tooltip": self._build_node_tooltip(
                service_id, service_data, discovery_failed=discovery_failed
            ),
        }

        return node

    def _normalize_service_category(self, value: str) -> str:
        """Return the documented topology category for a service type."""
        return _entry_for(self.SERVICE_CATEGORIES, value, value)

    def _extract_connections(self, services: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Extract connection edges between services based on target references.

        Only a target written as text names a service: a list, a mapping or a
        number, which a run refuses, gives no edge.

        Each edge's tooltip, which ECharts shows as HTML, is the text ECharts
        shows for an edge without one, "<source> > <target>" from the two
        service ids, with each id HTML-escaped and each brace written as an
        HTML entity (``_as_tooltip_template_text``).  The edge's label text,
        the protocol's name in upper case, sits in ``label_text``: the renderer
        draws it as written, and no formatter string is set, because ECharts
        would read one as a template.  An edge has no ``label`` of its own:
        ECharts reads an edge's own before the graph's, and the graph's says
        whether the labels show.  The overview's edges are copies of these and
        keep both texts.
        """
        edges = []
        service_ids = set(services.keys())

        for source_id, service_data in services.items():
            protocol = service_data.get("protocol", {})
            target_id = protocol.get("target")

            if isinstance(target_id, str) and target_id and target_id in service_ids:
                edge = {
                    "source": source_id,
                    "target": target_id,
                    "protocol": protocol.get("name", ""),
                    "protocol_version": protocol.get("version", ""),
                    "lineStyle": {
                        "width": 2 + len(service_data.get("ports", [])),
                        "curveness": 0.1,
                    },
                    "label_text": str(protocol.get("name") or "").upper(),
                    "tooltip": _as_tooltip_template_text(
                        f"{html.escape(str(source_id))} &gt; "
                        f"{html.escape(str(target_id))}"
                    ),
                }
                edges.append(edge)

        return edges

    def _create_network_group(self, network_env: Dict[str, Any]) -> Dict[str, Any]:
        """Describe a test's network environment.

        The group gives the environment's ``type``.  For ``shadow_ns`` it
        also gives ``properties``, the graph Shadow runs and the values that
        graph uses, and ``summary``, one line of plain text that a test's
        per-test header shows as a chip.  It reads the YAML as written, before
        any validation, by the rule the shadow_ns schema renders the graph
        with (``NetworkConfig.graph_gml``):

        - ``network.graph.type`` ``1_gbit_switch``: Shadow's built-in switch,
          with the stop time;
        - a graph that declares nodes: its node and edge counts, with the
          stop time;
        - otherwise the default one-node graph: the block's latency, jitter
          and packet loss, with the stop time.

        For a block a run loads, the summary names the graph the shadow_ns
        schema renders, and for a declared graph its node and edge counts; a
        latency, jitter or packet loss written as text, or a packet loss
        written as a bool, which a run also loads (the text "25" as 25, true
        as 1.0), is shown as written.  A block a run refuses, such as an
        unknown or upper-case graph type, nodes without edges or edges without
        nodes, still gets a summary: this view runs no validation, and the
        Config Builder's Validate reports the refusal.

        A latency, jitter or packet loss that the block leaves out takes the
        shadow_ns schema's default.  One written as null is shown as written,
        None, since a run refuses it and showing the default would show a
        value no run uses.  A null network block, graph, node list or edge list
        reads as empty, as does one of another type, such as a graph written
        as text.

        The block's latency, jitter and packet loss feed the default graph
        only, so the switch and a declared graph leave them out and the
        summary says they are ignored.  Other environments give an empty
        ``properties`` and no summary.
        """
        network_type = network_env.get("type", "unknown")

        group = {"type": network_type, "properties": {}}

        if network_type != "shadow_ns":
            return group

        network = network_env.get("network")
        network = network if isinstance(network, dict) else {}
        graph = network.get("graph")
        graph = graph if isinstance(graph, dict) else {}
        nodes = graph.get("nodes")
        nodes = nodes if isinstance(nodes, list) else []
        edges = graph.get("edges")
        edges = edges if isinstance(edges, list) else []
        stop_time = network_env.get("general", {}).get("stop_time")
        ignored = "(the block's latency, jitter and packet loss are ignored)"

        if graph.get("type", "gml") == "1_gbit_switch":
            group["properties"] = {"graph": "1_gbit_switch", "stop_time": stop_time}
            group["summary"] = f"Shadow 1_gbit_switch graph {ignored}"
        elif nodes:
            group["properties"] = {
                "graph": "gml",
                "graph_nodes": len(nodes),
                "graph_edges": len(edges),
                "stop_time": stop_time,
            }
            group["summary"] = (
                f"Shadow gml graph: {_as_count_text(len(nodes), 'node')}, "
                f"{_as_count_text(len(edges), 'edge')} {ignored}"
            )
        else:
            values = {
                name: (
                    network[name]
                    if name in network
                    else ShadowNetworkConfig.model_fields[name].default
                )
                for name in ("latency", "jitter", "packet_loss")
            }
            group["properties"] = {"graph": "default", **values, "stop_time": stop_time}
            group["summary"] = (
                "Shadow default graph: "
                f"latency {_as_milliseconds_text(values['latency'])}, "
                f"jitter {_as_milliseconds_text(values['jitter'])}, "
                f"packet loss {values['packet_loss']}"
            )

        return group

    def _calculate_node_size(self, service_data: Dict[str, Any]) -> int:
        """Calculate node size based on number of ports and complexity."""
        base_size = 40
        port_count = len(service_data.get("ports", []))
        return min(70, base_size + port_count * 3)

    def _build_node_tooltip(
        self, service_id: str, data: Dict[str, Any], discovery_failed: bool = False
    ) -> str:
        """Build HTML tooltip content for node.

        Below the implementation's name, the tooltip shows the description of
        the plugin of that name (``PluginService.get_plugin_detail``), or
        "Plugin: (no description)" when that plugin's description is empty
        or blank, or "Plugin not found" when no discovered plugin has that
        name.  With ``discovery_failed`` (the plugin discovery behind this
        render failed), a named implementation shows "Plugin lookup failed"
        and is not looked up.  Every value from the config, like the
        description, is HTML-escaped, and every brace in the tooltip is
        written as an HTML entity (``_as_tooltip_template_text``).  A missing,
        null or empty timeout shows "N/A", one that PANTHER reads as a whole
        number shows in seconds, and any other text as written
        (``_as_timeout_text``).
        """
        impl = data.get("implementation", {})
        proto = data.get("protocol", {})
        impl_name = impl.get("name")
        if impl_name and discovery_failed:
            plugin_line = "Plugin lookup failed"
        else:
            plugin = (
                self.plugin_service.get_plugin_detail(impl_name) if impl_name else None
            )
            description = (plugin.description or "").strip() if plugin else ""
            if plugin is None:
                plugin_line = "Plugin not found"
            elif description:
                plugin_line = f"Plugin: {html.escape(description)}"
            else:
                plugin_line = "Plugin: (no description)"

        # The renderer shows the tooltip as HTML: every value from the config
        # is escaped, as the plugin description is.  ECharts reads it as a
        # template, so its braces are written as entities once it is joined.
        lines = [
            f"<b>{html.escape(str(data.get('name', service_id)))}</b>",
            f"Type: {html.escape(str(impl.get('type', 'N/A')))}",
            f"Implementation: {html.escape(str(impl.get('name', 'N/A')))}",
            plugin_line,
            f"Protocol: {html.escape(str(proto.get('name', 'N/A')))} "
            f"{html.escape(str(proto.get('version', '')))}",
            f"Role: {html.escape(str(proto.get('role', 'N/A')))}",
            f"Timeout: {html.escape(_as_timeout_text(data.get('timeout')))}",
            f"Ports: {len(data.get('ports', []))}",
        ]

        if data.get("generate_new_certificates"):
            lines.append("🔒 Certificates enabled")

        if proto.get("target"):
            lines.append(f"→ Target: {html.escape(str(proto.get('target')))}")

        return _as_tooltip_template_text("<br>".join(lines))

    def get_scaling_factors(self, node_count: int) -> Dict[str, float]:
        """Return scaling factors for the node count.

        They keep the diagram fitting in its area and readable.
        """
        if node_count <= 4:
            return {"node_scale": 1.2, "label_font": 14, "edge_width": 2.5}
        elif node_count <= 8:
            return {"node_scale": 1.0, "label_font": 12, "edge_width": 2.0}
        elif node_count <= 12:
            return {"node_scale": 0.85, "label_font": 11, "edge_width": 1.5}
        else:
            return {"node_scale": 0.7, "label_font": 10, "edge_width": 1.0}


# Singleton instance for API usage
_topology_service_instance = None


def get_topology_service() -> TopologyService:
    """Get or create singleton TopologyService instance."""
    global _topology_service_instance
    if _topology_service_instance is None:
        _topology_service_instance = TopologyService()
    return _topology_service_instance

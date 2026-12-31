"""Topology Renderer: a native NiceGUI ECharts view of an experiment's topology."""

import json
import logging
import time
from typing import Any, Dict

from nicegui import ui

from panther.webapp.services.topology_service import TopologyService

logger = logging.getLogger(__name__)


class TopologyRenderer:
    """Native ECharts based topology diagram renderer."""

    def __init__(self):
        """Create the topology service and an empty render state."""
        self.topology_service = TopologyService()
        self.current_test_index = 0
        self.graph_data = None
        self.chart = None
        self.current_config_path = None
        self.current_loaded_config = None

    def render(self, config: Dict[str, Any], config_path: str = "") -> None:
        """Render complete topology diagram for given config.

        Args:
            config: The parsed configuration dictionary.
            config_path: The filesystem path of the loaded config file, used
                for navigation back to the config builder on node click.
        """
        self.graph_data = self.topology_service.parse_config_to_graph(config)
        self.current_test_index = 0
        self.current_config_path = config_path
        self.current_loaded_config = config

        if not self.graph_data.get("tests"):
            ui.label("No test cases found in configuration").classes("text-grey-6")
            return

        # View mode selector
        with ui.row().classes("items-center gap-4 q-mb-md"):
            view_mode = ui.toggle(
                {
                    "aggregated": "🔘 Full Config Overview",
                    "per_test": "⚪ Per Test View",
                },
                value="aggregated",
            ).classes("q-mr-auto")

        # Statistics panel
        stats = self.graph_data["aggregated"]
        with ui.row().classes("items-center gap-4 q-mb-md"):
            ui.chip(
                f"{stats['total_tests']} Tests", icon="checklist", color="#8c8c8c"
            ).props("outline dense")
            ui.chip(
                f"{stats['unique_services']} Services", icon="dns", color="#8c8c8c"
            ).props("outline dense")
            ui.chip(
                f"{stats['unique_connections']} Connections",
                icon="link",
                color="#8c8c8c",
            ).props("outline dense")

        diagram_area = ui.element("div").classes("w-full")

        def update_view(mode):
            diagram_area.clear()
            with diagram_area:
                if mode.value == "aggregated":
                    self._render_test_diagram(
                        self.graph_data["aggregated"], is_aggregated=True
                    )
                else:
                    # Render per-test tabs
                    test_names = [test["name"] for test in self.graph_data["tests"]]
                    with ui.tabs().classes("w-full q-mb-md") as tabs:
                        for name in test_names:
                            ui.tab(name)

                    with (
                        ui.tab_panels(tabs, value=test_names[0])
                        .classes("w-full")
                        .on("transition", self._on_test_change)
                    ):
                        for test in self.graph_data["tests"]:
                            with ui.tab_panel(test["name"]):
                                self._render_test_diagram(test)

        view_mode.on_value_change(update_view)

        # Initial render
        with diagram_area:
            self._render_test_diagram(self.graph_data["aggregated"], is_aggregated=True)

    def _render_test_diagram(
        self, test_data: Dict[str, Any], is_aggregated: bool = False
    ) -> None:
        """Render diagram for a single test case or aggregated view.

        A test's header shows its network environment type, its network
        group's summary when it has one (a Shadow test), and its execution
        environments; the aggregated view's header shows every network type.
        """
        nodes = test_data["nodes"]
        edges = test_data["edges"]
        scaling = self.topology_service.get_scaling_factors(len(nodes))

        # Network info header
        with ui.row().classes("items-center gap-4 q-mb-sm"):
            if is_aggregated:
                for network_type in test_data.get("network_types", []):
                    ui.chip(network_type, icon="lan", color="#8c8c8c").props("outline")
            else:
                ui.chip(test_data["network_type"], icon="lan", color="#8c8c8c").props(
                    "outline"
                )

                # A Shadow test's network summary, from the service's
                # _create_network_group; a chip shows it as plain text.
                summary = test_data.get("group", {}).get("summary")
                if summary:
                    ui.chip(summary, icon="hub", color="#8c8c8c").props("outline")

                if test_data["execution_environment"]:
                    for env in test_data["execution_environment"]:
                        ui.chip(env["type"], icon="settings", color="teal").props(
                            "outline"
                        )

            ui.label(f"{len(nodes)} services • {len(edges)} connections").classes(
                "text-body2 text-grey-7"
            )

        # Legend
        with ui.row().classes("gap-4 q-mb-md"):
            ui.chip("IUT", color="green").props("dense")
            ui.chip("TESTER", color="blue").props("dense")
            ui.chip("Server = Circle • Client = Rounded", color="grey-5").props(
                "dense outline"
            )

        # ECharts Graph
        options = self._build_echarts_options(test_data, scaling)

        # Store metadata about which test view this chart represents
        self._current_chart_is_aggregated = is_aggregated
        if not is_aggregated:
            self._current_chart_test_index = test_data.get(
                "index", self.current_test_index
            )

        chart_test_index = test_data.get("index", self.current_test_index)
        self.chart = ui.echart(options).classes("w-full h-[420px]")
        # "chart:click" is ECharts' own click, on a node or on an edge; a bare
        # "click" is the DOM's, which names neither.  The argument list is
        # required: ECharts' whole event is circular, so the browser cannot
        # send it.
        self.chart.on(
            "chart:click",
            lambda event, test_idx=chart_test_index, aggregated=is_aggregated: self._on_node_click(
                event,
                test_index_override=test_idx,
                is_aggregated=aggregated,
            ),
            ["componentType", "dataType", "name", "data"],
        )

    def _build_echarts_options(
        self,
        test_data: Dict[str, Any],
        scaling: Dict[str, float],
    ) -> Dict[str, Any]:
        """Build ECharts configuration options."""
        nodes = test_data["nodes"]
        edges = test_data["edges"]

        # Apply scaling factors
        scaled_nodes = []
        for node in nodes:
            scaled_node = node.copy()
            scaled_node["symbolSize"] = int(node["symbolSize"] * scaling["node_scale"])
            scaled_nodes.append(scaled_node)

        return {
            "tooltip": {
                "trigger": "item",
                ":formatter": "(params) => params.data && params.data.tooltip ? params.data.tooltip : (params.name || '')",
            },
            "animation": True,
            "animationDuration": 500,
            "animationEasingUpdate": "quinticInOut",
            "series": [
                {
                    "type": "graph",
                    "layout": "force",
                    "roam": True,
                    "draggable": True,
                    "focusNodeAdjacency": True,
                    "autoCurveness": True,
                    "nodes": scaled_nodes,
                    "links": edges,
                    # Both labels are functions, which NiceGUI builds from a
                    # ":"-prefixed key: ECharts reads a string formatter as a
                    # template, so "{b}" would draw a name holding "$&",
                    # "{c0}" or "{@x}" altered.  A function's text is drawn
                    # as returned.
                    "label": {
                        "show": True,
                        "position": "inside",
                        ":formatter": (
                            "(params) => params.name == null"
                            " ? '' : String(params.name)"
                        ),
                        "fontSize": scaling["label_font"],
                        "color": "#030303",
                        "fontWeight": "bold",
                    },
                    # An edge's params.data is its link as given: the label
                    # draws the link's label_text.  No link sets a label of
                    # its own, which ECharts would read before this "show".
                    "edgeLabel": {
                        "show": len(edges) <= 4,
                        "fontSize": 10,
                        ":formatter": (
                            "(params) => params.data"
                            " && params.data.label_text != null"
                            " ? String(params.data.label_text) : ''"
                        ),
                    },
                    "lineStyle": {
                        "color": "source",
                        "curveness": 0.1,
                        "width": scaling["edge_width"],
                        "opacity": 0.7,
                    },
                    "emphasis": {
                        "lineStyle": {
                            "width": scaling["edge_width"] * 1.5,
                            "opacity": 1,
                        }
                    },
                    "force": {
                        "repulsion": 250 * scaling["node_scale"],
                        "gravity": 0.05,
                        "edgeLength": 120 * scaling["node_scale"],
                        "layoutAnimation": True,
                    },
                }
            ],
        }

    def _on_test_change(self, event) -> None:
        """Handle test tab change."""
        self.current_test_index = event.args[0]
        logger.debug(f"Switched to test index: {self.current_test_index}")

    def _on_node_click(
        self,
        event,
        test_index_override: int | None = None,
        is_aggregated: bool | None = None,
    ) -> None:
        """Handle node click event - navigate to config builder with node context.

        ECharts reports a click on an edge too, with "edge" as its
        ``dataType``: an edge names no service, so its click starts nothing.

        The hand-off keeps an integer key as an integer, so 1 and the text
        "1" stay two services; the service's name is always text.

        It goes into the browser tab's own store: no other tab and no other
        browser reads it, and it is not written to disk.  The store keeps the
        key's type, which the page's address would turn into text.  Of that
        address the Config Builder reads only that a click opened it.
        """
        try:
            # NiceGUI ECharts event structure
            event_data = event.args[0] if isinstance(event.args, list) else event.args
            if event_data.get("dataType") == "edge":
                return
            data = event_data.get("data", event_data)

            node_id = data.get("id", "Unknown")
            node_name = data.get("name", "Unknown")

            logger.info(f"Node clicked: id={node_id}, name={node_name}")
            logger.debug(f"Full node data: {json.dumps(data, default=str)}")

            # Determine which test this node belongs to
            # In aggregated view, we need to find which test(s) contain this service
            # In per-test view, we know the current test index
            test_index = 0
            chart_is_aggregated = (
                is_aggregated
                if is_aggregated is not None
                else getattr(self, "_current_chart_is_aggregated", False)
            )
            if chart_is_aggregated:
                # Aggregated view: search all tests for this service
                if self.graph_data and self.current_loaded_config:
                    tests = self.current_loaded_config.get("tests", [])
                    for idx, test in enumerate(tests):
                        services = test.get("services", {})
                        if node_id in services:
                            test_index = idx
                            logger.debug(
                                f"Found service '{node_id}' in test index {idx} ({test.get('name', 'unnamed')})"
                            )
                            break
            else:
                # Per-test view: use the current test index
                test_index = (
                    test_index_override
                    if test_index_override is not None
                    else getattr(
                        self, "_current_chart_test_index", self.current_test_index
                    )
                )

            logger.info(
                f"Navigating to config builder: config_path={self.current_config_path}, "
                f"test_index={test_index}, service_id={node_id}"
            )

            # Strip the name of any aggregated annotations (like newlines for test counts)
            clean_name = str(node_name).split("\n")[0]

            # Leave the navigation data in this browser tab's store, which the
            # next page of the same tab reads
            from nicegui import app as nicegui_app

            nav_data = {
                "config_path": self.current_config_path or "",
                "test_index": str(test_index),
                "service_id": node_id,
                "service_name": clean_name,
                "source": "topology",
                "timestamp": time.time(),
            }
            nicegui_app.storage.tab["topology_nav"] = nav_data
            logger.info(f"Stored topology nav data in app.storage.tab: {nav_data}")

            # Navigate using JavaScript with query params AND debug logging
            from urllib.parse import urlencode

            params = {
                "config_path": self.current_config_path or "",
                "test_index": str(test_index),
                "service_id": node_id,
                "service_name": clean_name,
                "source": "topology",
            }
            query_string = urlencode(params)

            # Navigate to config builder
            ui.run_javascript(
                f"""
                // Debug logging from client side
                console.log("=== PANTHER Topology Node Click ===");
                console.log("Node clicked:", {json.dumps(clean_name)});
                console.log("Node ID:", {json.dumps(node_id)});
                console.log("Config Path:", {json.dumps(self.current_config_path or '')});
                console.log("Test Index:", {json.dumps(str(test_index))});
                console.log("=== Navigating to Config Builder ===");
                console.log("URL: /config?{query_string}");

                // Navigate to config builder
                window.location.href = "/config?{query_string}";
            """
            )

        except Exception as e:
            logger.error(f"Node click handler error: {e}", exc_info=True)
            ui.notify(f"Error navigating to config: {str(e)}", type="negative")

    def export_svg(self) -> None:
        """Export current diagram as SVG."""
        if self.chart:
            ui.notify("SVG export triggered", type="info")
            # ECharts SVG export will be implemented here

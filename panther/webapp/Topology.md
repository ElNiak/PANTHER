# PANTHER Topology Diagram Viewer

Native NiceGUI implementation for visualizing experiment configuration topologies.

---

## Architecture Overview

```
┌───────────────────────────────────────────────────────────┐
│                     Topology Page                          │
│  ┌─────────────────────────────────────────────────────┐  │
│  │  Config Selector                                   │  │
│  └─────────────────────────────────────────────────────┘  │
│  ┌─────────────────────────────────────────────────────┐  │
│  │  Info Panel (test count, services, network type)    │  │
│  └─────────────────────────────────────────────────────┘  │
│  ┌─────────────────────────────────────────────────────┐  │
│  │  Topology Card                                      │  │
│  │  ┌───────────────────────────────────────────────┐  │  │
│  │  │  View Mode Toggle                            │  │  │
│  │  └───────────────────────────────────────────────┘  │  │
│  │  ┌───────────────────────────────────────────────┐  │  │
│  │  │  Statistics Chips                            │  │  │
│  │  └───────────────────────────────────────────────┘  │  │
│  │  ┌───────────────────────────────────────────────┐  │  │
│  │  │  Network Environment Badges                  │  │  │
│  │  └───────────────────────────────────────────────┘  │  │
│  │  ┌───────────────────────────────────────────────┐  │  │
│  │  │  Legend                                      │  │  │
│  │  └───────────────────────────────────────────────┘  │  │
│  │  ┌───────────────────────────────────────────────┐  │  │
│  │  │  ECharts Graph Component                     │  │  │
│  │  └───────────────────────────────────────────────┘  │  │
│  └─────────────────────────────────────────────────────┘  │
└───────────────────────────────────────────────────────────┘
```

---

## Components

### 1. `panther/webapp/pages/topology.py`
**Main page entry point**
- Config file selector dropdown
- Loaded configuration details panel
- Diagram area container
- Refresh button handlers
- Config loading and validation
- Passes selected config path into renderer for cross-page navigation

### 2. `panther/webapp/services/topology_service.py`
**Data transformation service**
- Converts raw YAML config into graph model
- Service deduplication across tests
- Connection frequency counting
- Auto-scaling calculation based on node count
- Color coding and shape mapping
- Singleton factory pattern for API endpoints

### 3. `panther/webapp/components/topology/topology_renderer.py`
**ECharts visualization renderer**
- View mode selector (Aggregated / Per Test)
- Statistics display
- Network environment badges
- Legend rendering
- ECharts force-directed graph configuration
- Interaction handlers (click, hover, drag)
- Topology node -> config builder navigation bridge

### 4. `panther/webapp/api/topology_api.py`
**REST API endpoints**
- `/api/topology/configs` - list available config files
- `/api/topology/config/{filename}` - get graph data
- `/api/topology/config/{filename}/raw` - get raw config

---

## Core Features

### Aggregated View (Default)
- Shows **all unique services** across all tests in the config
- Each node displays usage count `× N`
- Edge thickness indicates how many times that connection is used
- All network environments used in the config are shown
- No duplicate services - every service appears exactly once

### Per Test View
- Original individual test diagrams
- Tabbed interface for switching between tests
- Shows the services of each test and their connections
- Shows a Shadow test's network summary chip: the graph Shadow runs and the values it uses
- Displays execution environment badges

### Node Click Navigation
- Clicking a node navigates to `/config` with full context of:
  - config file path
  - selected service id and display name
  - inferred test index
- Navigation context is saved in `nicegui.app.storage.tab["topology_nav"]`: only the browser tab that clicked reads it, once, and nothing is written to disk
- Config Builder, when its address says `source=topology`, takes `topology_nav` as soon as its browser connects, auto-loads the config file, opens the target test panel, then scrolls/highlights the target service; navigation data older than two minutes is ignored

### Visual Features
| Feature | Details |
|---|---|
| **Color Coding** | 🟢 Green = IUT (Implementation Under Test)<br>🔵 Blue = TESTER |
| **Shapes** | ● Circle = Server<br>▭ Rounded Rectangle = Client |
| **Node Size** | Calculated automatically based on number of ports |
| **Scaling** | Auto-adjusts font size, node size, spacing for 2-20+ services |
| **Interactions** | Drag nodes freely<br>Mouse wheel zoom<br>Pan canvas<br>Hover for node details<br>Click to open the service in the Config Builder |
| **Edges** | A line joins a client and its server; the shapes show which is which<br>Protocol name label on edge, in a graph of at most 4 edges |

### Statistics Panel
- Total number of tests in config
- Unique services count
- Unique connections count

---

## Implementation Details

### Technology Stack
- **100% Native NiceGUI** - No external dependencies, no CDNs
- **Apache ECharts** - Included natively in NiceGUI
- **Force Directed Layout** - Automatic node positioning
- **No Javascript build step** - The chart is configured in Python

### Scalability
| Config Size | Adaptations |
|---|---|
| 2-4 services | Large nodes, full labels, edges with labels |
| 5-8 services | Medium nodes, standard font size |
| 9-12 services | Reduced node size, smaller font |
| 13+ services | Smallest nodes and font |

### Performance
- The graph's data and sizes are computed in Python
- Layout and rendering happen client-side in the browser
- Smooth animations for layout updates

---

## Usage

1. Start the webapp:
   ```bash
   panther web
   ```

2. Navigate to **Topology** page

3. Select any experiment config file from the dropdown

4. Toggle between view modes:
   - **Full Config Overview** - See the big picture across all tests
   - **Per Test View** - Drill down into individual test topologies

5. Interact with the diagram:
   - Drag nodes to reposition them
   - Scroll mouse wheel to zoom
   - Click and drag background to pan
   - Hover over nodes for full details
   - Click a node to jump to its location in Config Builder

6. Topology -> Config Builder flow:
   - In **Aggregated view**, click resolves to the first matching test containing that service
   - In **Per Test view**, click preserves the currently selected test context
   - Config Builder loads the same config path and positions the editor on the selected test/service

---

## Design Principles

1. **Zero External Dependencies** - Only use NiceGUI built-in capabilities
2. **Graceful Degradation** - Sizes and labels adapt to the number of services
3. **Information Density** - Show as much useful information as possible without clutter
4. **Intuitive Navigation** - Users can switch between overview and detail views

---

## Data Model

### Node Structure

Every node, in a test's view and in the overview. The fields marked
"overview only" are on the overview's nodes alone.

```python
{
  "id": "service_identifier",      # the service's key, as YAML reads it: 1 is an integer
  "name": "Display Name",          # the service's name, or its id without one or
                                   # with a null one;
                                   # overview: "Display Name\n×8" (raw, drawn as canvas text)
  "category": "IUT" | "TESTERS",   # implementation.type, normalized; another type as given,
                                   # "default" without one
  "role": "server" | "client",     # protocol.role, "unknown" without one
  "protocol": "quic",
  "protocol_version": "rfc9000",
  "timeout": 30,                   # the service's timeout, None without one
  "ports": ["4443:4443", ...],
  "has_certificates": True,        # generate_new_certificates
  "target": "server_service",      # protocol.target, None without one
  "debug_compatible": True,        # implementation.debug_compatible, True without one
  "gperf_compatible": True,        # implementation.gperf_compatible, True without one
  "symbolSize": 49,                # 40 + 3 per port, at most 70 (the renderer scales it)
  "itemStyle": {"color": "#22c55e"},  # by category: IUT green, TESTERS blue, others grey
  "symbol": "circle" | "roundRect",   # roundRect for a client, circle otherwise
  "tooltip": "<b>Display Name</b><br>Type: iut<br>...",
                                   # HTML: every config value escaped, every brace
                                   # written as &#123; or &#125;, a missing, null or
                                   # empty timeout shown as "Timeout: N/A", one that
                                   # PANTHER reads as a whole number followed by "s"
                                   # (30 and "30": "Timeout: 30s"), and any other
                                   # text as written ("1m": "Timeout: 1m")
  # overview only
  "test_count": 8,                 # the tests that have the service
  "networks": ["docker_compose", "shadow_ns"],
  "execution_envs": ["strace", "gperf_cpu"],  # the environments that select the service
}
```

### Edge Structure

One edge per service whose `protocol.target` names a service of the same
test; a target that is not text gives no edge. The overview has one edge per
(source, target) pair, a copy of the first test's edge with the fields marked
"overview only".

```python
{
  "source": "client_service",
  "target": "server_service",
  "protocol": "quic",
  "protocol_version": "rfc9000",
  "lineStyle": {"width": 5, "curveness": 0.1},
                                   # width: 2 + 1 per port of the source, not capped;
                                   # overview: 1.5 + 0.5 per test that has the edge
  "label_text": "QUIC",            # the protocol's name, upper case, "" for a
                                   # missing or null one; raw: the
                                   # renderer's edge label function draws it as
                                   # written (a formatter string would be read
                                   # by ECharts as a template)
  "tooltip": "client_service &gt; server_service",
                                   # HTML: both ids escaped, every brace written
                                   # as &#123; or &#125;
  # overview only
  "count": 5,                      # the tests that have the edge
  "name": "quic ×5",               # raw: no tooltip shows it, no click reads it
}
```

An edge carries no `label` of its own, which ECharts would read before the
graph's. The graph's `edgeLabel.show` decides alone: the labels show in a graph
of at most 4 edges and are hidden in a denser one.

A null service, and a null `implementation`, `protocol` or `ports` in one, reads
as an empty one, in the nodes and in the edges.

### Network Group Structure

One `group` per test, none in the overview. It is read from the YAML as
written, before validation. Only `summary` is shown: a Shadow test's per-test
header shows it as a chip, next to the network type.

```python
{
  "type": "shadow_ns",             # network_environment.type, "unknown" without one
  "properties": {                  # empty for every other type
    "graph": "default",            # "default", "gml" (declares nodes) or "1_gbit_switch"
    "latency": 10,                 # default graph only: the block's value as written,
    "jitter": 10,                  # or the schema's default (10, 10, 0.0) when unset
    "packet_loss": 0.0,
    "stop_time": "100s",           # general.stop_time, None without one
  },
  "summary": "Shadow default graph: latency 10 ms, jitter 10 ms, packet loss 0.0",
}
```

A graph that declares nodes gives `{"graph": "gml", "graph_nodes": 2,
"graph_edges": 2, "stop_time": ...}` and the summary "Shadow gml graph: 2
nodes, 2 edges (the block's latency, jitter and packet loss are ignored)";
the switch gives `{"graph": "1_gbit_switch", "stop_time": ...}` and "Shadow
1_gbit_switch graph (the block's latency, jitter and packet loss are
ignored)". Shadow ignores the block's latency, jitter and packet loss for
both, so the group leaves them out. A bare int latency or jitter is shown in
the summary as milliseconds ("10 ms"); a string is shown as written.

---

## API Reference

### `TopologyService` Class
`panther/webapp/services/topology_service.py`

| Method | Description |
|---|---|
| `parse_config_to_graph(config)` | Main entry point. Converts raw config dict to complete graph structure including both individual tests and aggregated view |
| `_create_aggregated_view(all_tests)` | Deduplicates services and connections across all tests. Calculates usage counts and frequency metrics |
| `_parse_single_test(test, test_index)` | Parses individual test case into nodes and edges |
| `_create_node(service_id, service_data)` | Creates standardized node structure with all properties |
| `_extract_connections(services)` | Finds all connections between services based on `target` references |
| `_create_network_group(network_env)` | Describes the network environment; for shadow_ns, the graph kind and the values that graph uses, with a one-line summary (see Network Group Structure) |
| `_calculate_node_size(service_data)` | Calculates node visual size based on port count |
| `_build_node_tooltip(service_id, data)` | Generates HTML tooltip content |
| `get_scaling_factors(node_count)` | Returns adaptive scaling parameters based on total number of nodes |
| `get_topology_service()` | Singleton factory function for API usage |

---

### `TopologyRenderer` Class
`panther/webapp/components/topology/topology_renderer.py`

| Method | Description |
|---|---|
| `render(config, config_path)` | Main render entry point. Builds complete UI with view mode toggle, statistics and diagram |
| `_render_test_diagram(test_data, is_aggregated)` | Renders single diagram view. Handles both aggregated and per-test modes |
| `_build_echarts_options(test_data, scaling)` | Constructs full ECharts configuration object |
| `_on_node_click(event, test_index_override, is_aggregated)` | Node click event handler. Resolves target test, writes `topology_nav`, and triggers client-side redirect to Config Builder |
| `_on_test_change(event)` | Tab switch event handler |
| `export_svg()` | SVG export placeholder |

---

### Page Methods
`panther/webapp/pages/topology.py`

| Function | Description |
|---|---|
| `content()` | Page entry point called by NiceGUI router |
| `select_config(path)` | Config selection handler. Loads config, updates info panel and renders diagram |
| `refresh_config_list()` | Reloads available config files list |
| `refresh_diagram()` | Re-renders currently loaded diagram |

---

## Testing

### Topology Test Suite

1. `tests/unit/test_webapp/test_topology_service.py`
   - Verifies YAML -> graph transformation behavior and topology metadata:
     - server-only node creation
     - server+client node + directed edge extraction
     - multiple clients targeting one server
     - no edge when `target` does not exist
     - empty config behavior (`tests: []`)
     - aggregated deduplication (`test_count`, edge `count`, merged network and execution environments)
     - a test's edges keep their own width once the overview is built
     - overview edges stay apart per (source, target) pair, even when the ids joined by `->` read alike
     - per-test graph isolation and stable test indexes
     - shadow network group per graph kind: the default graph's `latency`, `jitter` and `packet_loss` (the schema's defaults when unset) and `stop_time`; a declared graph's node and edge counts; the `1_gbit_switch`; the summary line of each; a malformed or null block read without raising
     - node sizing rules and hard cap
     - scaling thresholds (4 / 8 / 12 / 13+ nodes)
     - default fallbacks for missing optional fields
     - category normalization (`iut`/`testers` -> `IUT`/`TESTERS`)

2. `tests/unit/test_webapp/test_topology_renderer_navigation.py`
   - Verifies renderer behavior and node-click navigation logic:
     - aggregated click stores first matching test index
     - per-test click uses explicit test index override
     - unknown aggregated service defaults to test index `0`
     - navigation query parameters are URL-encoded correctly
     - aggregated display labels are sanitized before navigation state is stored
     - dict-style event payload compatibility
     - on the rendered chart, a node's click as ECharts sends it opens that service: in the overview in the first test that has it, in the per-test view in that chart's own test
     - on the rendered chart, a click on an edge and a plain DOM click start nothing, and the edge's click logs nothing
     - ECharts option generation and scaling behavior
     - edge label suppression on dense graphs
     - validates required `topology_nav` fields:
       `config_path`, `test_index`, `service_id`, `service_name`, `source`

3. `tests/unit/test_webapp/test_topology_renderer_network_header.py`
   - Verifies the per-test header's network summary chip:
     - a Shadow test's summary chip follows its network type chip
     - the default graph's chip shows the values Shadow runs
     - no summary chip for another network environment or in the overview

4. `tests/unit/test_webapp/test_topology_labels_draw_names_as_written.py`
   - Checks the chart options the label text comes from, not what the canvas draws; in the overview and in the per-test view:
     - the series' node label and edge label are function formatters whose sources are pinned: the node's returns the node's name as text, the edge's returns its link's raw `label_text`, and either returns `''` when the value is missing
     - neither the series' node label nor its edge label sets a string `formatter`
     - no node and no link carries a `label` of its own, and the series sets no emphasis label or edge label: ECharts reads an item's label before the series'
     - the link carries its protocol name upper-cased in `label_text`, and the nodes carry their names as written (in the overview, followed by the `×N` count line)

5. `tests/unit/test_webapp/test_topology_navigation_banner_shows_the_service_name_as_text.py`
   - Verifies the Config Builder's load after a topology click:
     - the banner shows the service's name as text
     - the config path, the service id and the service name are used as the topology page stored them, not URL-decoded

### Commands (Topology Only)

1. Run the topology test suite:
   ```bash
   .venv/bin/pytest tests/unit/test_webapp/test_topology_service.py tests/unit/test_webapp/test_topology_renderer_navigation.py tests/unit/test_webapp/test_topology_renderer_network_header.py tests/unit/test_webapp/test_topology_labels_draw_names_as_written.py tests/unit/test_webapp/test_topology_navigation_banner_shows_the_service_name_as_text.py -q -n0 --no-cov
   ```

2. Show collected topology tests:
   ```bash
   .venv/bin/pytest tests/unit/test_webapp/test_topology_service.py tests/unit/test_webapp/test_topology_renderer_navigation.py tests/unit/test_webapp/test_topology_renderer_network_header.py tests/unit/test_webapp/test_topology_labels_draw_names_as_written.py tests/unit/test_webapp/test_topology_navigation_banner_shows_the_service_name_as_text.py --collect-only -q -n0 --no-cov
   ```

### Avoiding Common Errors

- Use `.venv/bin/pytest` so the same virtual environment is used as the project.
- Keep topology validation scoped to the five files above to avoid unrelated webapp failures.
- Use `--no-cov` for quick, stable local checks when you only need pass/fail status.
- Browser/Selenium integration tests are intentionally excluded from the topology suite because they require additional host dependencies (Chrome/ChromeDriver/system libraries) and often fail in restricted environments.

---

## Future Enhancements

- [ ] SVG / PNG export
- [ ] Test filtering checkboxes
- [ ] Highlight on hover which tests use selected node
- [ ] Network environment clustering
- [ ] Execution environment filtering
- [ ] Right click context menus
- [ ] Live status indicators for running experiments

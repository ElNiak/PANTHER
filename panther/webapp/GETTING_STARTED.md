# Getting Started: PANTHER Web Dashboard

This guide gets you from zero to productive in your first day working on the PANTHER
web dashboard. It is designed for developers who are new to the codebase. Follow it
step by step.

**What you will learn:**
- How to install and run the webapp locally
- The code structure and key files to read first
- How the service layer connects the UI to PANTHER's backend
- Where to find the architecture docs

## Prerequisites

- **Python 3.10+** installed (`python --version` to check)
- **git** for version control
- **A modern browser** (Chrome or Firefox recommended)
- **Docker** — only needed to run real experiments; not required for webapp UI development
- **Familiarity with Python** — the webapp is pure Python (no JavaScript required)
- **Basic NiceGUI knowledge** recommended — see [NiceGUI documentation](https://nicegui.io/documentation)

## Step 1: Setup (30 minutes)

```bash
# Clone the repository with its submodules (the Ivy tester needs them)
git clone --recurse-submodules https://github.com/ElNiak/PANTHER.git
cd PANTHER

# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate

# Install PANTHER with web dependencies
pip install -e ".[web,dev]"
```

Verify:
```bash
panther --help          # Should show CLI commands including 'web'
python -c "import nicegui; print(nicegui.__version__)"   # Should print 3.x
python -c "from panther.webapp.components.forms.pydantic_form import PydanticForm; print('OK')"  # Should print OK
```

## Step 2: Run the Webapp (5 minutes)

```bash
panther web --reload
```

Open `http://localhost:8080`. You should see a sidebar with 7 navigation links.

Click through every page and note the current status:

| Page | Route | Status |
|------|-------|--------|
| Dashboard | `/` | Working -- stat cards, quick actions |
| Config Builder | `/config` | Working -- PydanticForm editors, YAML preview, import/export |
| Topology | `/topology` | Working -- read-only graph of a config's services; a node click opens it in the Config Builder |
| Experiments | `/experiments` | Working -- launch, live logs via WebObserver |
| Results | `/results` | Working -- table; a row click opens the run's details in a dialog |
| Plugins | `/plugins` | Working -- plugin cards grouped by type |
| My Page | `/my-page` | Starter page to copy when you add a page |

## Step 3: Understand the Code (1 hour)

Read these files in this order:

### Webapp files (your main working area):

1. **`panther/webapp/app.py`** -- Application factory. Registers every page.
2. **`panther/webapp/components/layout.py`** -- Shared sidebar, header. `app.py` puts every page in it.
3. **`panther/webapp/pages/plugins.py`** -- Simplest complete page. Shows the pattern: import service -> call method -> render.
4. **`panther/webapp/services/plugin_service.py`** -- Simplest service. Wraps `PluginManager`.
5. **`panther/webapp/pages/config_builder.py`** -- The config builder: PydanticForm editors beside a YAML editor.

### Core PANTHER files (read, rarely edit):

6. **`panther/config/core/models/global_config.py`** -- Pydantic models (GlobalConfig, LoggingConfig, DockerConfig, PathsConfig). These are what the config builder forms generate UIs for.
7. **`panther/core/experiment_manager.py`** -- Central orchestrator. Read `ExperimentManager.__init__` to understand the constructor signature.
8. **`panther/core/observer/base/observer_interface.py`** -- `IObserver`, the interface that the webapp's `WebObserver` (`panther/webapp/infra/web_observer.py`) implements.
9. **`panther/core/reporting/status_collector.py`** -- ExperimentSummary, TestResult, ServiceHealthSummary. The results page parses these.

## Step 4: PydanticForm Exploration (1 hour)

The config builder uses `PydanticForm` — a custom component that recursively
renders any Pydantic `BaseModel` as editable NiceGUI widgets.

```python
from panther.webapp.components.forms.pydantic_form import PydanticForm, FormConfig
from panther.config.core.models.global_config import LoggingConfig

# PydanticForm handles nested models, enums, Optional fields, etc. automatically
form = PydanticForm(LoggingConfig, config=FormConfig(section_style="card"))
data = form.get_value()  # Returns validated dict
form.set_value({"level": "DEBUG"})
```

Run `panther web --reload` and navigate to `/config` to see PydanticForm in action.

See `panther/webapp/components/forms/pydantic_form.py` for the implementation and
`tests/integration/test_pydantic_form_browser.py` for comprehensive tests.

## Step 5: Check the Main Behaviours (15 minutes)

1. **Results row-click**: Navigate to `/results`. Click a row. The run's details should open in a dialog.
2. **Config service**: It resolves paths relative to the project root. The Config Builder and the Topology page should list the files of `experiment-config/base/`.
3. **Experiment service**: It runs an experiment through `asyncio.to_thread()`. The launch should not block the UI.

## Step 5.5: Understanding the Integration Layer

The webapp uses 4 service wrappers to talk to PANTHER core. Pages do not call the core managers directly — services handle error wrapping, async safety, and threading concerns. This is the key abstraction to understand before building new features.

| I want to... | Use this service | Key methods |
|-------------|-----------------|-------------|
| Load/validate a config | `ConfigService` | `load_config()`, `validate_config_detailed()`, `save_config()` |
| Run an experiment | `ExperimentService` | `run_experiment()`, `stop()`, `status`, `is_running`, `stop_requested`, `tests_running` |
| Get live updates during a run | `ExperimentService` | `web_observer.subscribe()` for events (keep its handle, pass it to `web_observer.unsubscribe()`); `register_callbacks()` for log lines and status strings |
| Browse past results | `ResultsService` | `list_experiments()`, `get_experiment_detail()`, `get_test_detail()` |
| List available plugins | `PluginService` | `list_plugins()`, `get_plugin_detail()`, `get_plugin_manifest()` |

**Important patterns:**
- `ExperimentService` is a singleton — get it via `get_experiment_service()`. It persists log buffer and status across page navigations.
- The other services in this table are instantiated in each page's `content()` function as needed.
- Experiment execution runs in a background thread (`asyncio.to_thread`). For events, subscribe with `experiment_svc.web_observer.subscribe(handler, event_types=...)` and keep the handle it returns; for formatted log lines and status strings, use `experiment_svc.register_callbacks(on_log, on_status)`. When the page's client is deleted (`client.on_delete`), pass that handle to `experiment_svc.web_observer.unsubscribe()` and call `unregister_callbacks()` with the same pair, to prevent stale callbacks. Do not do it in `client.on_disconnect`: a tab that lost its connection for a moment comes back to the same client.

For full API reference and architectural details, see `ARCHITECTURE.md` § "Service Layer Pattern".

## Step 6: Read the Architecture

Now read the architecture doc:

- **`panther/webapp/ARCHITECTURE.md`** -- Design decisions, integration patterns, data models, scope

Run the existing test suite to make sure everything works:
```bash
pytest tests/unit/test_webapp/ -v -o "addopts=-v --tb=short"
# Check that all tests pass
```

## Key Concepts

### NiceGUI Basics
- Every UI element is a Python object: `ui.label("text")`, `ui.button("click me")`
- Layout uses context managers: `with ui.row():`, `with ui.card():`
- Styling via Quasar classes: `.classes('text-h4 text-primary')`
- Binding: `ui.input().bind_value(model, 'field_name')`
- Events: `button.on('click', handler)`
- Charts: `ui.echart({'xAxis': ..., 'series': ...})`

### Pydantic in PANTHER
- All config models inherit from `BaseConfig` (extends Pydantic `BaseModel`)
- `model.model_dump()` -> dict, `ModelClass(**data)` -> validated instance
- Validation errors are `pydantic.ValidationError` with per-field messages

### The Service Layer
- Pages do not call the core managers directly; from the core they import only config models and event types
- Services wrap core classes, handle errors, provide async-safe interfaces
- Each service maps to one core component (see ARCHITECTURE.md)

### PydanticForm
- `PydanticForm(ModelClass)` renders any Pydantic BaseModel as editable widgets
- `form.get_value()` returns a validated dict; `form.set_value(data)` populates fields
- `FormConfig` controls layout: section style (expansion/card/flat), advanced toggle, CSS prefix
- Nested models are handled recursively; enums become dropdowns; Optional[BaseModel] gets a toggle
- See `panther/webapp/components/forms/pydantic_form.py` for implementation details

## Understanding Config as a Graph

PANTHER config files describe a graph: services are nodes, protocol relationships are
edges, and network environments group them. See `ARCHITECTURE.md` § "Config Model
Hierarchy" for the data model and § "Visual Topology Editor" for graph-relevant fields.

## NiceGUI JavaScript Interop

When building custom interactive components (e.g., a topology editor), you may need
to bridge between Python and browser-side JavaScript. NiceGUI provides
`ui.run_javascript()` for this:

```python
# Execute JS and get a result back
result = await ui.run_javascript('document.title')

# Dispatch custom events from JS to Python
container = ui.element('div')
container.on('my-event', lambda e: print(e.args))
ui.run_javascript(f'''
    const el = document.getElementById("{container.id}");
    el.dispatchEvent(new CustomEvent("my-event", {{
        detail: {{key: "value"}},
        bubbles: true
    }}));
''')
```

See the [NiceGUI documentation on JavaScript](https://nicegui.io/documentation)
for more patterns.

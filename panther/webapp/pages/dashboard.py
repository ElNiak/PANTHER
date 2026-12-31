"""Dashboard page -- overview with summary statistics and quick actions.

Provides an overview of the PANTHER (Protocol ANalysis and Testing
Harness for Extensible Research) system status.

This is the landing page users see when they open the webapp.  Below a
"PANTHER Dashboard" header it renders two sections:

1. **Overview cards** -- static statistics read once per render: total
   registered plugins (via ``PluginService``), number of past experiment
   runs (via ``ResultsService``), and the name of the currently loaded
   configuration file (from ``app.storage.general``).

2. **Quick-action buttons** -- navigation shortcuts to the config builder,
   results browser, and plugin pages.

This content shows no live experiment state: it subscribes to no events,
and its cards change only when the page is rendered again.  On ``/`` it is
wrapped in the shared layout (``create_layout``), whose sidebar activity
feed and toasts do follow events live.

NiceGUI patterns used:
    * ``ui.row`` / ``ui.card`` for the card grid layout.
    * ``ui.navigate.to`` for the quick-action buttons.

Data sources:
    * ``PluginService.list_plugins()``
    * ``ResultsService.count_experiments()``
    * ``app.storage.general`` for ``output_dir`` and ``config_path``
"""

import logging
from pathlib import Path

from nicegui import app, ui

from panther.webapp.components.display.stat_cards import stat_card
from panther.webapp.services.experiment_service import get_experiment_service
from panther.webapp.services.plugin_service import PluginService
from panther.webapp.services.results import ResultsService

logger = logging.getLogger(__name__)


def content():
    """Render the dashboard page content.

    Called by the NiceGUI router when the user navigates to ``/``.
    The function is structured as a single top-to-bottom layout builder:

    1. Instantiates ``PluginService`` and ``ResultsService``, makes sure
       the ``ExperimentService`` singleton exists, and queries the static
       counts.
    2. Adds the "PANTHER Dashboard" header.
    3. Builds the "Overview" row of ``stat_card`` components.
    4. Adds a "Quick Actions" row with navigation buttons.
    """
    logger.info("Loading dashboard page")
    output_dir = app.storage.general.get("output_dir", "outputs")

    plugin_svc = PluginService()
    results_svc = ResultsService(output_dir)
    # Kept on purpose; do not delete it as dead code.  The page reads nothing
    # from the experiment service, but this call makes sure its singleton
    # exists (step 1 above) without relying on create_layout() having run
    # first.  On ``/``, create_layout() fetches the singleton first, so it
    # exists here and this call changes nothing.  When content() runs without
    # the layout (as the dashboard browser tests register it) and no singleton
    # exists yet, this call builds it, and its __init__ restores the saved
    # observer state.
    get_experiment_service()

    plugin_count = len(plugin_svc.list_plugins())
    experiment_count = results_svc.count_experiments()
    logger.debug(
        "Dashboard stats: %d plugins, %d experiments", plugin_count, experiment_count
    )
    config_path = app.storage.general.get("config_path")

    with ui.card().classes("q-pa-lg shadow-4 full-width"):
        # Header
        with ui.row().classes("items-center q-mb-lg"):
            ui.icon("dashboard", size="md").classes("q-mr-sm text-primary")
            ui.label("PANTHER Dashboard").classes(
                "text-h4 text-weight-bold text-primary"
            )

        # Overview Section
        with ui.card().classes("q-pa-md q-mb-lg shadow-2"):
            ui.label("Overview").classes("text-h6 text-weight-medium q-mb-md")
            with ui.row().classes("gap-4 justify-center"):
                stat_card(
                    "Plugins", str(plugin_count), icon="extension", color="primary"
                )
                stat_card(
                    "Past Experiments",
                    str(experiment_count),
                    icon="history",
                    color="secondary",
                )
                stat_card(
                    "Loaded Config",
                    Path(config_path).name if config_path else "None",
                    icon="description",
                    color="accent",
                )

        ui.separator().classes("q-mb-lg")

        # Quick Actions Section
        with ui.card().classes("q-pa-md shadow-2"):
            ui.label("Quick Actions").classes("text-h6 text-weight-medium q-mb-md")
            with ui.row().classes("gap-3 justify-center flex-wrap"):
                ui.button(
                    "New Config",
                    icon="add",
                    color="positive",
                    on_click=lambda: ui.navigate.to("/config"),
                ).classes("q-px-lg")
                ui.button(
                    "Browse Results",
                    icon="folder",
                    color="info",
                    on_click=lambda: ui.navigate.to("/results"),
                ).classes("q-px-lg")
                ui.button(
                    "View Plugins",
                    icon="extension",
                    color="warning",
                    on_click=lambda: ui.navigate.to("/plugins"),
                ).classes("q-px-lg")

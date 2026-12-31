"""ServiceHealthCard — compact service status display.

Renders a NiceGUI card summarising the health of a single service
(IUT or tester) from a completed PANTHER (Protocol ANalysis and Testing
Harness for Extensible Research) experiment.  The card shows the service
name, a colour-coded status badge, the service type, exit code, and any
error summary.  An optional test-name badge links the service to the
test it participated in.

Used by the results dashboard to give an at-a-glance overview of all
services that ran during an experiment.
"""

from nicegui import ui

from panther.webapp.components.status.status_badge import status_badge
from panther.webapp.services.results.test_data_mixin import shown_text


def service_health_card(service: dict):
    """Render a card showing service name, status badge, exit code, and errors.

    The values come from a file, so each is shown as text, whatever its type; a
    status that is not text shows as ``unknown``.

    Args:
        service: Dictionary describing a service instance with keys:

            * ``service_name`` (str) — display name (e.g. ``"picoquic_server"``).
            * ``service_type`` (str) — ``"iut"`` or ``"tester"``.
            * ``status`` (str) — lifecycle status (``"completed"``,
              ``"failed"``, ``"running"``, etc.).
            * ``exit_code`` (int | None) — process exit code, if available.
            * ``exit_note`` (str | None) — what to show beside the exit code.
            * ``error_summary`` (str | None) — one-line error description.
            * ``test_name`` (str | None) — optional test association.
    """
    with ui.card().classes("w-full q-pa-sm"):
        with ui.row().classes("items-center gap-2"):
            name = shown_text(service.get("service_name", "Unknown"))
            ui.label(name).classes("text-subtitle2")
            status = service.get("status", "unknown")
            status_badge(shown_text(status) if isinstance(status, str) else "unknown")

        with ui.column().classes("gap-1 q-mt-xs"):
            test_name = service.get("test_name")
            if test_name:
                ui.badge(shown_text(test_name), color="blue-grey").props(
                    "outline"
                ).classes("text-caption q-mb-xs")
            service_type = shown_text(service.get("service_type", "N/A"))
            ui.label(f"Type: {service_type}").classes("text-caption text-grey-7")
            exit_code = service.get("exit_code")
            if exit_code is not None:
                note = service.get("exit_note")
                shown_note = f" ({shown_text(note)})" if note else ""
                ui.label(f"Exit code: {shown_text(exit_code)}{shown_note}").classes(
                    "text-caption text-grey-7"
                )
            error = service.get("error_summary")
            if error:
                ui.label(f"Error: {shown_text(error)}").classes(
                    "text-caption text-red-7"
                )

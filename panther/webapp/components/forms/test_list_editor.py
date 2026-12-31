"""TestListEditor — accordion-based editor for ``List[TestConfig]``.

Renders each test as a collapsible expansion panel containing a full
``PydanticForm`` for the PANTHER (Protocol ANalysis and Testing Harness
for Extensible Research) experiment configuration builder.  Only one
panel is open at a time (accordion behaviour via the ``group`` parameter),
keeping the UI compact even when many tests are configured.

Each panel header shows the test name (or ``"(unnamed)"``), plus
duplicate and delete action buttons.  The "Add Test" button appends a
new empty panel and opens it automatically.

The editor exposes the same ``.get_value()`` / ``.set_value()`` contract
used by all config builder widgets, enabling the config builder page to
round-trip test data through YAML import/export.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from nicegui import ui

logger = logging.getLogger(__name__)


class TestListEditor:
    """Accordion editor for ``List[TestConfig]``.

    Manages an ordered list of test configurations, each rendered as a
    ``PydanticForm`` inside a collapsible ``ui.expansion`` panel.

    Exposes ``get_value()`` / ``set_value()`` matching the widget interface
    used by the config builder's YAML-to-form sync logic.

    Example::

        editor = TestListEditor()
        editor.set_value([{"name": "handshake"}, {"name": "transfer"}])
        tests = editor.get_value()  # list of dicts
    """

    def __init__(self) -> None:
        """Initialise an empty test list with an 'Add Test' button."""
        self._test_data: list[dict[str, Any]] = []
        self._forms: list[Any] = []  # PydanticForm instances
        self._expansions: list[Any] = []
        self._preferred_open_index: int | None = None
        with ui.column().classes("w-full"):
            self._container = ui.column().classes("w-full gap-2 panther-test-list")
            ui.button(
                "Add Test",
                icon="add",
                on_click=self._add_test,
            ).props(
                "flat dense size=sm"
            ).classes("q-mt-xs")

    # ── Public API ──────────────────────────────────────────────

    def get_value(self) -> list[dict[str, Any]]:
        """Return all tests as a list of dicts for YAML serialization."""
        return [f.get_value() for f in self._forms]

    def update_form_field(self, test_idx: int, field_name: str, value: Any) -> None:
        """Push a value into a test form's widget binding."""
        if test_idx < len(self._forms):
            self._forms[test_idx].set_field_value(field_name, value)

    def set_value(
        self, tests: list[dict[str, Any]], open_index: int | None = None
    ) -> None:
        """Load a list of test dicts (e.g. from YAML import/load)."""
        self.set_open_test_index(open_index)
        self._test_data = list(tests) if tests else []
        self._forms = []
        self._rebuild()

    def set_open_test_index(self, test_idx: int | None) -> None:
        """Set which test panel should open after the next rebuild."""
        if test_idx is None:
            self._preferred_open_index = None
            return
        try:
            self._preferred_open_index = max(0, int(test_idx))
        except (TypeError, ValueError):
            self._preferred_open_index = None

    def open_test(self, test_idx: int) -> bool:
        """Open the expansion panel for a specific test index."""
        if not 0 <= test_idx < len(self._expansions):
            logger.debug(
                "Cannot open test index %s; only %d panels",
                test_idx,
                len(self._expansions),
            )
            return False

        expansion = self._expansions[test_idx]
        if hasattr(expansion, "open"):
            expansion.open()
            self.set_open_test_index(test_idx)
            return True
        return False

    # ── Internal ────────────────────────────────────────────────

    def _snapshot(self) -> None:
        """Capture current form values into ``_test_data``."""
        if self._forms:
            self._test_data = [f.get_state() for f in self._forms]

    def _rebuild(self) -> None:
        """Clear and re-render all expansion panels from ``_test_data``."""
        from panther.config.core.models.experiment import TestConfig
        from panther.webapp.components.forms.pydantic_form import (
            FormConfig,
            PydanticForm,
        )

        self._container.clear()
        self._forms = []
        self._expansions = []

        with self._container:
            if not self._test_data:
                ui.label("No tests configured. Click 'Add Test' to begin.").classes(
                    "text-caption text-grey-5 q-py-sm"
                )
                return

            open_index = self._preferred_open_index
            if open_index is None or not 0 <= open_index < len(self._test_data):
                open_index = 0

            for idx, test_data in enumerate(self._test_data):
                label = self._get_label(idx, test_data)
                exp = ui.expansion(
                    text=label,
                    icon="science",
                    group="test-configs",
                ).classes(f"w-full panther-test-panel panther-test-panel-{idx}")
                self._expansions.append(exp)

                # Header actions (duplicate / delete)
                with exp.add_slot("header"):
                    with ui.row().classes(
                        "w-full items-center justify-between no-wrap"
                    ):
                        with ui.row().classes("items-center gap-1"):
                            ui.icon("science").classes("text-grey-7")
                            ui.label(label).classes("text-subtitle2")
                        with ui.row().classes("items-center gap-0"):
                            ui.button(
                                icon="content_copy",
                                on_click=lambda _, i=idx: self._duplicate_test(i),
                            ).props("flat dense round size=sm").tooltip("Duplicate")
                            ui.button(
                                icon="delete",
                                on_click=lambda _, i=idx: self._remove_test(i),
                            ).props("flat dense round size=sm color=negative").tooltip(
                                "Delete"
                            )

                # Form content inside the expansion
                with exp:
                    form = PydanticForm(
                        TestConfig, config=FormConfig(keep_undeclared=True)
                    )
                    if test_data:
                        form.set_value(test_data)
                        form.open_to_notes()
                    self._forms.append(form)

                # Auto-open the requested panel, falling back to the first test.
                if idx == open_index:
                    exp.open()

    def _add_test(self) -> None:
        """Append an empty test and rebuild."""
        self._snapshot()
        self._test_data.append({})
        self.set_open_test_index(len(self._test_data) - 1)
        self._rebuild()

    def _duplicate_test(self, idx: int) -> None:
        """Deep-copy test at *idx*, append, and rebuild."""
        self._snapshot()
        if idx < len(self._test_data):
            cloned = copy.deepcopy(self._test_data[idx])
            # Append "(copy)" to the name to avoid duplicate name validation errors
            name = cloned.get("name", "")
            if name:
                cloned["name"] = f"{name} (copy)"
            self._test_data.append(cloned)
            self.set_open_test_index(len(self._test_data) - 1)
            self._rebuild()

    def _remove_test(self, idx: int) -> None:
        """Remove test at *idx* and rebuild."""
        self._snapshot()
        if idx < len(self._test_data):
            self._test_data.pop(idx)
            if self._test_data:
                self.set_open_test_index(min(idx, len(self._test_data) - 1))
            else:
                self.set_open_test_index(None)
            self._rebuild()

    @staticmethod
    def _get_label(idx: int, data: dict[str, Any]) -> str:
        """Generate a display label for the expansion header."""
        name = data.get("name", "")
        if name and str(name).strip():
            return f"Test {idx + 1}: {name}"
        return f"Test {idx + 1} (unnamed)"

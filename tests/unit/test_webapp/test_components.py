"""Tests for webapp UI components: their data, and the health card."""

import pytest


class TestStatusBadge:
    def test_color_mapping(self):
        from panther.webapp.components.status.status_badge import _STATUS_COLORS

        assert _STATUS_COLORS["completed"] == "green"
        assert _STATUS_COLORS["failed"] == "red"
        assert _STATUS_COLORS["running"] == "amber"
        assert _STATUS_COLORS["unknown"] == "grey"

    def test_all_statuses_have_colors(self):
        from panther.webapp.components.status.status_badge import _STATUS_COLORS

        for status in [
            "completed",
            "passed",
            "failed",
            "running",
            "stopped",
            "timeout",
            "idle",
            "unknown",
        ]:
            assert status in _STATUS_COLORS


class TestErrorBoundary:
    def test_import(self):
        from panther.webapp.components.status.error_boundary import error_boundary

        assert callable(error_boundary)


class TestNotifications:
    def test_imports(self):
        from panther.webapp.components.status.notifications import (
            notify_error,
            notify_info,
            notify_success,
            notify_warning,
        )

        assert all(
            callable(f)
            for f in [notify_success, notify_error, notify_warning, notify_info]
        )


class TestExperimentProgress:
    def test_import(self):
        from panther.webapp.components.status.progress_bar import ExperimentProgress

        assert ExperimentProgress is not None


class TestComponentExports:
    def test_init_exports(self):
        from panther.webapp.components import (
            ExperimentProgress,
            error_boundary,
            notify_error,
            notify_info,
            notify_success,
            notify_warning,
            service_health_card,
            status_badge,
        )

        assert all(
            x is not None
            for x in [
                ExperimentProgress,
                error_boundary,
                notify_error,
                notify_info,
                notify_success,
                notify_warning,
                service_health_card,
                status_badge,
            ]
        )


class TestServiceHealthCard:
    @pytest.mark.parametrize(
        ("exit_code", "exit_note", "shown"),
        [
            (1, "violation reported", ["Exit code: 1 (violation reported)"]),
            (139, None, ["Exit code: 139"]),
            (0, ["x"], ["Exit code: 0 (['x'])"]),
            (None, None, []),
        ],
        ids=["noted", "bare", "a-note-of-any-type", "no-code"],
    )
    def test_the_card_shows_the_exit_code_with_its_note(
        self, render_client, exit_code, exit_note, shown
    ):
        from nicegui import ui

        from panther.webapp.components import service_health_card

        service = {"service_name": "s", "exit_code": exit_code, "exit_note": exit_note}
        with render_client("/exit-note-card") as client:
            service_health_card(service)
            texts = [
                element.text
                for element in client.layout.descendants()
                if isinstance(element, ui.label)
            ]

        assert [text for text in texts if text.startswith("Exit code")] == shown

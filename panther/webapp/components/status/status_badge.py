"""StatusBadge — colour-coded status indicator badge.

Provides the ``status_badge()`` function that renders a NiceGUI
``ui.badge`` whose background colour is determined by the status string.
Used throughout the PANTHER (Protocol ANalysis and Testing Harness for
Extensible Research) web dashboard to visually indicate experiment, test,
and service lifecycle states (completed, failed, running, idle, etc.).
"""

from nicegui import ui

_STATUS_COLORS = {
    "completed": "green",
    "passed": "green",
    "failed": "red",
    "running": "amber",
    "in_progress": "amber",
    "interrupted": "orange",
    "stopped": "orange",
    "timeout": "deep-orange",
    "idle": "grey",
    "unknown": "grey",
}

# The group a status is counted and filtered under goes with its colour.
_COLOR_GROUPS = {
    "green": "completed",
    "red": "failed",
    "amber": "running",
    "orange": "interrupted",
    "deep-orange": "timeout",
    "grey": "unknown",
}


def status_color(status: str) -> str:
    """Return the badge colour of an experiment, test or service status.

    Args:
        status: Status string, in any case.

    Returns:
        The Quasar colour name from ``_STATUS_COLORS``, grey for a status that
        is not in it.
    """
    return _STATUS_COLORS.get(status.lower(), "grey")


def status_group(status: str) -> str:
    """Return the group a status is counted and filtered under.

    Args:
        status: Status string, in any case.

    Returns:
        ``"completed"``, ``"failed"``, ``"running"``, ``"interrupted"``,
        ``"timeout"`` or ``"unknown"``: the one that has the status's colour, so
        ``"passed"`` is with ``"completed"`` and ``"stopped"`` with
        ``"interrupted"``, and a status without a colour of its own is
        ``"unknown"``.
    """
    return _COLOR_GROUPS.get(status_color(status), "unknown")


def status_badge(status: str) -> ui.badge:
    """Render a colour-coded badge for experiment/test/service status.

    Maps the status string (case-insensitive) to a colour with
    ``status_color()``.  Unknown statuses default to grey.

    Args:
        status: Status string such as ``"completed"``, ``"failed"``,
            ``"running"``, ``"idle"``, or ``"unknown"``.

    Returns:
        A NiceGUI ``ui.badge`` element with the capitalised status text
        and the mapped background colour.
    """
    return ui.badge(status.capitalize(), color=status_color(status))

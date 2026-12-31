"""My Page -- a starter page to copy when adding a new page to the web UI."""

from nicegui import ui


def content():
    """Render the starter page: a heading and one example button."""
    ui.label("My Page").classes("text-h5")
    # ... build UI here
    # For example, you can add a button:
    ui.button("Click me", on_click=lambda: ui.notify("Button clicked"))

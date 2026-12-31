"""The Results log browser draws a service's stderr apart from its stdout."""

from pathlib import Path

import pytest
from nicegui import Client, app, ui

from panther.webapp.components.display.service_log_browser import service_log_browser
from panther.webapp.services.results import ResultsService

STDERR_CLASS = "panther-log-stderr"
STDERR_BORDER = "3px solid #f44336"
TEST_NAME = "test_one"
SERVICE = "picoquic_server"
PAGE = "/service-log-browser-styles-stderr"


@pytest.fixture
def client(render_client):
    """Yield a NiceGUI client to render into; ``render_client`` cleans it up."""
    with render_client(PAGE) as rendered:
        yield rendered


def _write_phase(experiment: Path, phase: str, **logs: str) -> None:
    """Write one phase's log files where ResultsService reads them."""
    phase_dir = experiment / TEST_NAME / "logs" / SERVICE / phase
    phase_dir.mkdir(parents=True)
    for stream, text in logs.items():
        (phase_dir / f"{stream}.log").write_text(text, encoding="utf-8")


def _render(client: Client, experiment: Path) -> dict[str, ui.code]:
    """Render the browser for the service and return its code blocks by content."""
    service_log_browser(
        ResultsService(str(experiment)), str(experiment), TEST_NAME, SERVICE
    )
    elements = list(client.layout.descendants())
    errors = [
        e.text
        for e in elements
        if isinstance(e, ui.label) and e.text.endswith(": Error")
    ]
    assert errors == []
    return {e.content.strip(): e for e in elements if isinstance(e, ui.code)}


def _is_drawn_as_stderr(block: ui.code) -> bool:
    return (
        STDERR_CLASS in block.classes
        and block.style.get("border-left") == STDERR_BORDER
    )


def test_tabbed_phase_draws_only_its_stderr_block_in_red(client, tmp_path):
    _write_phase(
        tmp_path, "runtime", stdout="server listening\n", stderr="bind failed\n"
    )

    blocks = _render(client, tmp_path)

    assert _is_drawn_as_stderr(blocks["bind failed"])
    stdout_block = blocks["server listening"]
    assert STDERR_CLASS not in stdout_block.classes
    assert "border-left" not in stdout_block.style


def test_stderr_only_phase_is_drawn_in_red(client, tmp_path):
    _write_phase(tmp_path, "compile", stderr="error: missing header\n")

    blocks = _render(client, tmp_path)

    assert _is_drawn_as_stderr(blocks["error: missing header"])


def test_stdout_only_phase_has_no_stderr_mark(client, tmp_path):
    _write_phase(tmp_path, "runtime", stdout="all good\n")

    blocks = _render(client, tmp_path)

    block = blocks["all good"]
    assert STDERR_CLASS not in block.classes
    assert "border-left" not in block.style


def test_a_render_leaves_no_startup_handler(render_client, tmp_path):
    """The client's outbox and each ``ui.code``'s timer register a startup handler."""
    _write_phase(
        tmp_path, "runtime", stdout="server listening\n", stderr="bind failed\n"
    )
    before = len(app._startup_handlers)

    with render_client(PAGE) as client:
        _render(client, tmp_path)

    assert len(app._startup_handlers) == before

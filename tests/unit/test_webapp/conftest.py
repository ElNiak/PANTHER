"""Fixtures for webapp tests."""

import asyncio
import json
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

import pytest


@pytest.fixture
def render_client(monkeypatch) -> Callable[..., AbstractContextManager[Any]]:
    """Return a factory whose context renders into a fresh NiceGUI client.

    ``with render_client("/path") as client:`` enters a ``Client`` for a page
    at ``/path``, with a request for that address, a ``?query`` included.  On
    leaving, even on a failure, it deletes the client and drops every startup
    handler registered during the render: before the app
    starts, the client's outbox and each ``ui.timer`` (``ui.code`` starts
    one) register through ``app.on_startup``, and nothing else removes them.
    The handlers are dropped even when building the client or deleting it
    raises.  ``app.reset()`` would remove them too, but it also clears
    ``app.storage``.

    A factory rather than a yield fixture, so that a test can leave the
    context and check what it left behind.

    ``render_client("/path", tab_id="a")`` stands for a page whose browser tab
    has connected: it reads and writes that tab's ``app.storage.tab``, which
    every client of the same tab id shares until the test ends.

    Returns:
        A function that takes a page path, and a tab id when the browser is
        to count as connected, and returns the context manager.
    """
    # Imported here: NiceGUI is the optional "web" extra, and the fixtures
    # below this one do not need it.
    from nicegui import Client, app
    from nicegui.observables import ObservableDict
    from nicegui.page import page
    from starlette.requests import Request

    @contextmanager
    def render(path: str, tab_id: str | None = None) -> Iterator[Client]:
        handlers = app._startup_handlers
        before = len(handlers)
        try:
            address = urlsplit(path)
            request = Request(
                {
                    "type": "http",
                    "method": "GET",
                    "scheme": "http",
                    "server": ("test", 80),
                    "path": address.path,
                    "query_string": address.query.encode(),
                    "headers": [],
                }
            )
            client = Client(page(address.path), request=request)
            client.tab_id = tab_id
            if tab_id is not None and tab_id not in app.storage._tabs:
                monkeypatch.setitem(app.storage._tabs, tab_id, ObservableDict())
            try:
                with client:
                    yield client
            finally:
                client.delete()
        finally:
            del handlers[before:]

    return render


@pytest.fixture
def connect_browser() -> Callable[..., None]:
    """Return a function that runs a page's connect handlers, as NiceGUI does.

    ``connect_browser(client)`` runs the coroutine handlers that the page gave
    to ``client.on_connect``, inside the client, to their end;
    ``connect_browser(client, handler)`` runs only that one, for a client that
    is a mock.  They run on an event loop of their own, which leaves the
    thread's current loop alone.
    """

    def connect(client, *handlers):
        async def run():
            with client:
                for handler in handlers or client.connect_handlers:
                    await handler()

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(run())
        finally:
            loop.close()

    return connect


@pytest.fixture
def output_dir(tmp_path):
    """Create a temporary output directory with mock experiment data.

    Mimics the actual output structure: outputs/<timestamp>/
    Each directory under outputs/ is an experiment (single-level).
    """
    # Experiment directory directly under tmp_path (single-level)
    exp_dir = tmp_path / "2026-01-15_10-00-00"
    exp_dir.mkdir()

    (exp_dir / "experiment.log").write_text(
        "INFO: Experiment started\nINFO: Test passed\n"
    )

    # experiment_summary.json
    summary = {
        "experiment_id": "2026-01-15_10-00-00",
        "status": "completed",
        "tests": {
            "total": 2,
            "passed": 1,
            "failed": 1,
            "results": [
                {
                    "name": "0_test_basic",
                    "status": "passed",
                    "duration": 10.5,
                    "start_time": "2026-01-15T10:00:00",
                    "end_time": "2026-01-15T10:00:10",
                },
                {
                    "name": "1_test_advanced",
                    "status": "failed",
                    "duration": 25.0,
                    "start_time": "2026-01-15T10:00:11",
                    "end_time": "2026-01-15T10:00:36",
                    "error_message": "Tester failed",
                },
            ],
        },
    }
    (exp_dir / "experiment_summary.json").write_text(json.dumps(summary))

    (exp_dir / "EXPERIMENT_REPORT.md").write_text("# Experiment Report\nAll done.\n")

    # Test subdirectory with test.log and events
    test_dir = exp_dir / "0_test_basic"
    test_dir.mkdir()
    (test_dir / "test.log").write_text("Test log content")
    (test_dir / "test_config.yaml").write_text("name: test_basic\n")
    (test_dir / "events.jsonl").write_text(
        '{"event_type": "test.started", "timestamp": "2026-01-15T10:00:00"}\n'
        '{"event_type": "test.completed", "timestamp": "2026-01-15T10:00:10"}\n'
    )

    # Logs directory with service subdirectories
    logs_dir = test_dir / "logs"
    logs_dir.mkdir()
    svc_dir = logs_dir / "picoquic_server"
    svc_dir.mkdir()
    compile_dir = svc_dir / "compile"
    compile_dir.mkdir()
    (compile_dir / "stdout.log").write_text("Compiling...\nDone.")
    (compile_dir / "stderr.log").write_text("")

    analysis_dir = test_dir / "analysis"
    analysis_dir.mkdir()
    (analysis_dir / "analysis_results.json").write_text(
        json.dumps({"results": {"passed": True, "analysis_summary": "All good"}})
    )

    # Second test directory (failed)
    test_dir2 = exp_dir / "1_test_advanced"
    test_dir2.mkdir()
    (test_dir2 / "test.log").write_text("Test advanced log")
    (test_dir2 / "test_config.yaml").write_text("name: test_advanced\n")

    return tmp_path


@pytest.fixture
def topology_2_service():
    """A minimal 2-service topology dict: QUIC client → server.

    Useful for testing YAML↔graph conversion: 2 nodes, 1 directed edge
    (client targets server via ProtocolConfig.target).
    """
    return {
        "name": "quic_client_server",
        "network_environment": {"type": "docker_compose"},
        "services": {
            "picoquic_server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {
                    "name": "quic",
                    "version": "rfc9000",
                    "role": "server",
                },
            },
            "picoquic_client": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {
                    "name": "quic",
                    "version": "rfc9000",
                    "role": "client",
                    "target": "picoquic_server",
                },
            },
        },
    }


@pytest.fixture
def topology_3_service():
    """A 3-service topology dict: IUT server + IUT client + tester.

    Useful for testing topologies with mixed node types: 3 nodes
    (2 IUT + 1 tester), 2 directed edges (client→server, tester→server).
    """
    return {
        "name": "quic_with_tester",
        "network_environment": {"type": "docker_compose"},
        "services": {
            "picoquic_server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {
                    "name": "quic",
                    "version": "rfc9000",
                    "role": "server",
                },
            },
            "picoquic_client": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {
                    "name": "quic",
                    "version": "rfc9000",
                    "role": "client",
                    "target": "picoquic_server",
                },
                "depends_on": ["picoquic_server"],
            },
            "ivy_tester": {
                "implementation": {"name": "ivy", "type": "testers"},
                "protocol": {
                    "name": "quic",
                    "version": "rfc9000",
                    "role": "client",
                    "target": "picoquic_server",
                },
                "depends_on": ["picoquic_server"],
            },
        },
    }


@pytest.fixture
def sample_yaml():
    """Return a minimal valid PANTHER experiment YAML string."""
    return """\
logging:
  level: INFO
tests:
  - name: "Basic Test"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
      client:
        implementation:
          name: ivy
          type: testers
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server
"""

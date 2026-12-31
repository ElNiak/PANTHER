"""``panther web --reload`` and the reload child it starts.

NiceGUI's reloader serves from a child process that re-imports the console
script, so the script's own ``__main__`` guard never runs there. ``web``
therefore sets a marker before the server starts, and the CLI module runs the
CLI on import when it sees that marker, without exiting, so the child
registers the pages and goes on to serve. These tests pin both halves: which
invocations set the marker, and what importing the CLI module does with and
without it.
"""

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from click.testing import CliRunner

from panther import __version__
from panther.cli.commands.web import WEB_RELOAD_CHILD_ENV
from panther.cli.core.main import cli

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _child_python(code: str, extra_env: dict) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter that imports this checkout's panther.

    Args:
        code: Source passed to ``python -c``.
        extra_env: Variables added to the child's environment, which never
            carries the reload marker otherwise.

    Returns:
        The finished process, with text stdout and stderr.
    """
    env = {k: v for k, v in os.environ.items() if k != WEB_RELOAD_CHILD_ENV}
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture
def reload_marker_cleared(monkeypatch):
    """Remove the reload marker now, and restore its earlier state after the test.

    ``web --reload`` writes the marker straight into ``os.environ``. A marker
    left set in a worker would make any later import of the CLI module run the
    CLI. ``delenv``, with its default ``raising=True``, raises ``KeyError`` on
    an absent variable. ``setenv`` first records the variable's state before
    the test, so the teardown, undoing in reverse order, restores that state
    (deleting the variable when it was absent), whatever ``web`` wrote.
    """
    monkeypatch.setenv(WEB_RELOAD_CHILD_ENV, "")
    monkeypatch.delenv(WEB_RELOAD_CHILD_ENV)


@pytest.fixture
def fake_web_server(monkeypatch):
    """Stand in for NiceGUI and the web app, recording each ui.run call.

    No plugin is searched for: test_web_loads_the_plugin_lists.py covers that
    part of the start.

    Returns:
        A list that receives, per ui.run call, its keyword arguments and the
        reload marker's value at that moment.
    """
    calls = []

    def run(**kwargs):
        calls.append({"kwargs": kwargs, "marker": os.environ.get(WEB_RELOAD_CHILD_ENV)})

    nicegui = types.ModuleType("nicegui")
    nicegui.ui = types.SimpleNamespace(run=run)
    app = types.ModuleType("panther.webapp.app")
    app.create_app = lambda **kwargs: None
    monkeypatch.setitem(sys.modules, "nicegui", nicegui)
    monkeypatch.setitem(sys.modules, "panther.webapp.app", app)
    forms = types.ModuleType("panther.webapp.components.forms.plugin_forms")
    forms.ensure_plugins_discovered = lambda: None
    monkeypatch.setitem(sys.modules, forms.__name__, forms)
    service = types.ModuleType("panther.webapp.services.plugin_service")
    service.PluginService = lambda: types.SimpleNamespace(list_plugins=lambda: [])
    monkeypatch.setitem(sys.modules, service.__name__, service)
    return calls


def test_web_reload_sets_the_reload_marker_before_the_server_starts(
    reload_marker_cleared, fake_web_server
):
    """With --reload, the marker is set when ui.run starts the reloader."""
    result = CliRunner().invoke(cli, ["web", "--reload"])

    assert result.exit_code == 0, result.output
    assert len(fake_web_server) == 1
    assert fake_web_server[0]["kwargs"]["reload"] is True
    assert fake_web_server[0]["marker"] == "1"


def test_web_without_reload_leaves_the_marker_unset(
    reload_marker_cleared, fake_web_server
):
    """A plain ``panther web`` starts no reload child, so it sets no marker."""
    result = CliRunner().invoke(cli, ["web"])

    assert result.exit_code == 0, result.output
    assert fake_web_server[0]["kwargs"]["reload"] is False
    assert fake_web_server[0]["marker"] is None
    assert WEB_RELOAD_CHILD_ENV not in os.environ


_IMPORT_AS_RELOAD_CHILD = (
    "import sys\n"
    "sys.argv = ['panther', '--version']\n"
    "import panther.cli.core.main\n"
    "print('import returned')\n"
)


def test_cli_module_runs_the_cli_on_import_when_the_marker_is_set():
    """With the marker, importing the CLI module runs the CLI and returns.

    This is what the reload child does: it imports the console script, which
    imports the CLI module. The CLI must run (here, ``--version``) and must not
    exit, because the child goes on to serve.
    """
    result = _child_python(_IMPORT_AS_RELOAD_CHILD, {WEB_RELOAD_CHILD_ENV: "1"})

    lines = result.stdout.splitlines()
    assert result.returncode == 0, result.stderr
    assert f"panther, version {__version__}" in lines
    assert lines[-1] == "import returned"


def test_cli_module_runs_nothing_on_import_without_the_marker():
    """Without the marker, importing the CLI module only registers commands."""
    result = _child_python(_IMPORT_AS_RELOAD_CHILD, {})

    lines = result.stdout.splitlines()
    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("panther, version") for line in lines)
    assert lines[-1] == "import returned"

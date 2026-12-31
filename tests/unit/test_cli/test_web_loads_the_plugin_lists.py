"""``panther web`` loads its two plugin lists before it opens its address.

The start page, the plugins page and a topology graph list plugins through
``PluginService``, and the configuration editor runs a search of its own. Both
take seconds the first time, on the one thread that serves every page. The
command therefore loads the list and then runs the editor's search before the
server starts, in the process that serves: the only one, or the child that
``--reload`` starts. A load that fails is logged and the server still starts.
The load is also PANTHER's first contact with Docker, which may start after the
web app.
"""

import importlib
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from click.testing import CliRunner

from panther.cli.commands.web import WEB_RELOAD_CHILD_ENV
from panther.cli.core.main import cli

_REPO_ROOT = Path(__file__).resolve().parents[3]
_NOTICE = "Loading the plugin lists before the pages open."


@pytest.fixture
def steps(monkeypatch):
    """Record the start's steps in order; no page is registered or served.

    The reload marker is cleared, and its earlier state restored afterwards:
    ``web --reload`` writes it straight into ``os.environ``.
    """
    from nicegui import ui

    done = []
    app = types.ModuleType("panther.webapp.app")
    app.create_app = lambda **kwargs: done.append("pages registered")
    monkeypatch.setitem(sys.modules, "panther.webapp.app", app)
    monkeypatch.setattr(ui, "run", lambda **kwargs: done.append("server started"))
    monkeypatch.setenv(WEB_RELOAD_CHILD_ENV, "")
    monkeypatch.delenv(WEB_RELOAD_CHILD_ENV)
    return done


@pytest.fixture
def loads(monkeypatch, steps):
    """Replace both loads by a note in ``steps``."""
    forms = importlib.import_module("panther.webapp.components.forms.plugin_forms")
    service = importlib.import_module("panther.webapp.services.plugin_service")
    monkeypatch.setattr(
        service.PluginService,
        "list_plugins",
        lambda self: steps.append("plugin list loaded") or [],
    )
    monkeypatch.setattr(
        forms, "ensure_plugins_discovered", lambda: steps.append("editor's search run")
    )


@pytest.fixture
def forms_not_searched(monkeypatch):
    """Import the form helpers anew, as in a process that made no search yet.

    The editor's search runs once per process, and another test may have made
    it. The module in use before comes back after the test.
    """
    name = "panther.webapp.components.forms.plugin_forms"
    package = importlib.import_module("panther.webapp.components.forms")
    monkeypatch.setattr(package, "plugin_forms", importlib.import_module(name))
    monkeypatch.delitem(sys.modules, name)
    return importlib.import_module(name)


_LOADED_THEN_SERVED = [
    "pages registered",
    "plugin list loaded",
    "editor's search run",
    "server started",
]


def test_the_list_and_then_the_editors_search_load_before_the_server_starts(
    steps, loads
):
    result = CliRunner().invoke(cli, ["web"])

    assert result.exit_code == 0, result.output
    assert steps == _LOADED_THEN_SERVED
    assert result.output.count(_NOTICE) == 1


def test_the_reload_child_loads_the_lists(steps, loads, monkeypatch):
    """The child runs the same command again, with the marker set."""
    monkeypatch.setenv(WEB_RELOAD_CHILD_ENV, "1")

    result = CliRunner().invoke(cli, ["web", "--reload"])

    assert result.exit_code == 0, result.output
    assert steps == _LOADED_THEN_SERVED
    assert result.output.count(_NOTICE) == 1


def test_the_process_that_only_watches_for_reload_loads_nothing(steps, loads):
    result = CliRunner().invoke(cli, ["web", "--reload"])

    assert result.exit_code == 0, result.output
    assert steps == ["pages registered", "server started"]
    assert _NOTICE not in result.output


def test_loads_that_fail_are_logged_and_the_server_starts(
    steps, forms_not_searched, monkeypatch
):
    """Both loads raise inside, and each is logged by the module it fails in."""
    service = importlib.import_module("panther.webapp.services.plugin_service")

    def fail_as(text):
        def fail(*args, **kwargs):
            raise RuntimeError(text)

        return fail

    monkeypatch.setattr(
        "panther.plugins.plugin_manager.PluginManager", fail_as("no manager")
    )
    monkeypatch.setattr(
        "panther.plugins.core.plugin_discovery.PluginDiscovery", fail_as("no search")
    )
    warnings = []
    for module in (forms_not_searched, service):
        monkeypatch.setattr(
            module.logger,
            "warning",
            lambda text, *args, **kwargs: warnings.append(
                (text % args, str(sys.exc_info()[1]))
            ),
        )

    result = CliRunner().invoke(cli, ["web"])

    assert result.exit_code == 0, result.output
    assert steps == ["pages registered", "server started"]
    assert warnings == [
        ("Failed to discover plugins: no manager", "no manager"),
        ("Plugin discovery failed", "no search"),
    ]


def test_a_plugin_that_exits_as_it_is_imported_does_not_stop_the_start(
    steps, forms_not_searched, monkeypatch
):
    """``sys.exit()`` in a plugin's main file passes both loads' own handling."""

    def leave(*args, **kwargs):
        raise SystemExit(3)

    monkeypatch.setattr("panther.plugins.plugin_manager.PluginManager", leave)
    monkeypatch.setattr("panther.plugins.core.plugin_discovery.PluginDiscovery", leave)
    warnings = []
    # A command that never warns has no such name, and then tells nothing
    monkeypatch.setattr(
        "panther.cli.commands.web.warning_message", warnings.append, raising=False
    )

    result = CliRunner().invoke(cli, ["web"])

    assert result.exit_code == 0, result.output
    assert steps == ["pages registered", "server started"]
    line = "A plugin called sys.exit() as it was imported (exit code 3)."
    assert warnings == [line, line]


# Runs the command as the console script or as the reload child does, with a
# stand-in for the server that asks for both lists as the pages do.
_START = """
import json, os, sys
from nicegui import ui

def run(**kwargs):
    from panther.plugins.core.plugin_decorators import get_decorated_plugins
    from panther.plugins.core.plugin_discovery import PluginDiscovery
    from panther.webapp.components.forms.plugin_forms import list_available_plugins
    from panther.webapp.services.plugin_service import PluginService

    searches = []
    search = PluginDiscovery.discover_plugins

    def counted(self, *args, **kwargs):
        searches.append(1)
        return search(self, *args, **kwargs)

    PluginDiscovery.discover_plugins = counted
    listed = sorted(p.name for p in PluginService().list_plugins())
    offered = sorted(p["name"] for p in list_available_plugins())
    print("SERVED " + json.dumps([listed, offered, len(searches)]), flush=True)

ui.run = run
import panther.cli.core.main as command

if not os.environ.get(command.WEB_RELOAD_CHILD_ENV):
    command.main()
"""


@pytest.mark.parametrize("child", [False, True], ids=["plain", "reload-child"])
def test_a_page_of_a_started_server_searches_for_no_plugin(tmp_path, child):
    """In a fresh process, both lists are whole and no page starts a search."""
    env = {k: v for k, v in os.environ.items() if k != WEB_RELOAD_CHILD_ENV}
    env.update(
        PYTHONPATH=str(_REPO_ROOT),
        HOME=str(tmp_path),
        DOCKER_HOST=f"unix://{tmp_path}/no-docker.sock",
    )
    arguments = ["web", "--output-dir", str(tmp_path / "outputs")]
    if child:
        env[WEB_RELOAD_CHILD_ENV] = "1"
        arguments.append("--reload")

    result = subprocess.run(
        [sys.executable, "-c", _START, *arguments],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )

    lines = result.stdout.splitlines()
    served = [line for line in lines if line.startswith("SERVED ")]
    assert len(served) == 1, result.stdout + result.stderr
    listed, offered, searches = json.loads(served[0].removeprefix("SERVED "))
    assert searches == 0
    assert listed == offered
    assert {"picoquic", "docker_compose"} <= set(listed)
    notices = [i for i, line in enumerate(lines) if line.startswith(_NOTICE)]
    assert len(notices) == 1
    assert notices[0] < lines.index(served[0])


# The web app starts while Docker is off; Docker starts; a run hands its
# configuration to the plugin manager. The stand-in for the Docker SDK answers
# only then, and only at the address Docker has.
_DOCKER_STARTS_LATER = """
import json, os, sys
from pathlib import Path
from unittest.mock import MagicMock

import docker
from nicegui import ui

address, arguments = sys.argv[1], sys.argv[2:]
started = Path("docker-has-started")
contacts = []

def contact():
    contacts.append(os.environ["DOCKER_HOST"])
    if started.exists() and contacts[-1] == address:
        return MagicMock()
    raise docker.errors.DockerException("no answer")

def run(**kwargs):
    from panther.config.core.models.global_config import GlobalConfig
    from panther.plugins.plugin_manager import PluginManager

    at_the_start = len(contacts)
    started.touch()
    manager = PluginManager(global_config=GlobalConfig())
    connected = manager.docker_builder.is_docker_available()
    print("RUN " + json.dumps([at_the_start, contacts[at_the_start:], connected]))

docker.from_env = contact
ui.run = run
sys.argv = ["panther", *arguments]
import panther.cli.core.main as command
command.main()
"""


@pytest.mark.parametrize("by_context", [False, True], ids=["variable", "context"])
def test_a_run_uses_a_docker_that_started_after_the_web_app(tmp_path, by_context):
    """Also when its address is that of a docker context made as it started."""
    commands = tmp_path / "bin"
    commands.mkdir()
    fake_docker = commands / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        '[ "$1 $2" = "context inspect" ] || exit 1\n'
        "[ -e docker-has-started ] && name=later || name=earlier\n"
        """printf '{"Endpoints": {"docker": {"Host": "unix:///%s.sock"}}}' $name\n"""
    )
    fake_docker.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in (WEB_RELOAD_CHILD_ENV, "DOCKER_HOST")
    }
    env.update(
        PYTHONPATH=str(_REPO_ROOT),
        HOME=str(tmp_path),
        PATH=f"{commands}{os.pathsep}{env['PATH']}",
    )
    address = "unix:///later.sock" if by_context else "unix:///usual.sock"
    if not by_context:
        env["DOCKER_HOST"] = address

    result = subprocess.run(
        [sys.executable, "-c", _DOCKER_STARTS_LATER, address, "web"]
        + ["--output-dir", str(tmp_path / "outputs")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )

    output = result.stdout + result.stderr
    ran = [line for line in result.stdout.splitlines() if line.startswith("RUN ")]
    assert len(ran) == 1, output
    at_the_start, by_the_run, connected = json.loads(ran[0].removeprefix("RUN "))
    assert at_the_start == 1, output
    assert by_the_run == [address]
    assert connected is True

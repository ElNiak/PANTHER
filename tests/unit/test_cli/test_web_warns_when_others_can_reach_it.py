"""``panther web`` has no login, and says so when others can reach its address.

An address that only this computer reaches gets no warning. The server is
replaced: nothing is served, and no plugin is searched for.
"""

import sys
import types

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli

WARNING = (
    "There is no login: anyone who reaches {}:8080 can start experiments on this "
    "computer."
)


@pytest.fixture
def served(monkeypatch):
    """Stand in for NiceGUI and the web app; return the hosts that were served."""
    hosts = []
    nicegui = types.ModuleType("nicegui")
    nicegui.ui = types.SimpleNamespace(run=lambda **given: hosts.append(given["host"]))
    app = types.ModuleType("panther.webapp.app")
    app.create_app = lambda **given: None
    forms = types.ModuleType("panther.webapp.components.forms.plugin_forms")
    forms.ensure_plugins_discovered = lambda: None
    service = types.ModuleType("panther.webapp.services.plugin_service")
    service.PluginService = lambda: types.SimpleNamespace(list_plugins=lambda: [])
    for module in (nicegui, app, forms, service):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return hosts


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "my-host"])
def test_an_address_that_others_reach_gets_a_warning(served, host):
    """One line on the terminal; the server starts as before."""
    result = CliRunner().invoke(cli, ["web", "--host", host])

    assert result.exit_code == 0, result.output
    assert result.output.count(WARNING.format(host)) == 1
    assert served == [host]


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--host", "localhost"],
        ["--host", "LocalHost"],
        ["--host", "127.0.0.2"],
        ["--host", "::1"],
    ],
    ids=["default", "localhost", "LocalHost", "127.0.0.2", "::1"],
)
def test_an_address_of_this_computer_alone_gets_none(served, arguments):
    """The default is one of them."""
    result = CliRunner().invoke(cli, ["web", *arguments])

    assert result.exit_code == 0, result.output
    assert "no login" not in result.output
    assert len(served) == 1

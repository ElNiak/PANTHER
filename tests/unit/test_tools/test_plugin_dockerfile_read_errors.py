"""A plugin's Dockerfile that cannot be read adds no tool beyond Docker itself.

The analyzer lists the tools a ``Dockerfile`` installs as external
dependencies. A Dockerfile it cannot open or decode adds none of them; any
other error is not hidden.
"""

import builtins

import pytest

from panther.tools.plugins import plugin_migration_tool
from panther.tools.plugins.plugin_migration_tool import PluginAnalyzer


def _plugin(tmp_path):
    plugin = tmp_path / "made"
    plugin.mkdir()
    (plugin / "made.py").write_text("VALUE = 1\n")
    return plugin


def test_a_readable_dockerfile_lists_its_tools(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "Dockerfile").write_text("RUN apt-get install -y valgrind cmake gcc\n")

    found = PluginAnalyzer().analyze_plugin_directory(plugin)["external_dependencies"]

    assert sorted(found) == ["cmake>=3.10", "docker>=20.0", "gcc", "valgrind>=3.15"]


def test_an_undecodable_dockerfile_adds_only_docker(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "Dockerfile").write_bytes(b"RUN apt-get install valgrind \xff\xfe\n")

    found = PluginAnalyzer().analyze_plugin_directory(plugin)["external_dependencies"]

    assert found == ["docker>=20.0"]


def test_a_dockerfile_that_cannot_be_opened_adds_only_docker(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "Dockerfile").mkdir()

    found = PluginAnalyzer().analyze_plugin_directory(plugin)["external_dependencies"]

    assert found == ["docker>=20.0"]


def test_another_error_is_not_hidden(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    (plugin / "Dockerfile").write_text("RUN apt-get install -y gcc\n")

    def open_but_not_the_dockerfile(path, *args, **kwargs):
        if str(path).endswith("Dockerfile"):
            raise ValueError("not an I/O error")
        return builtins.open(path, *args, **kwargs)

    monkeypatch.setattr(
        plugin_migration_tool, "open", open_but_not_the_dockerfile, raising=False
    )

    with pytest.raises(ValueError, match="not an I/O error"):
        PluginAnalyzer().analyze_plugin_directory(plugin)

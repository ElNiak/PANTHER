"""A plugin's README that cannot be read leaves its description unset.

The analyzer reads the first prose line of ``README.md`` as the description.
A README it cannot open or decode is skipped; any other error is not hidden.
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


def test_a_readable_readme_gives_the_description(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "README.md").write_text("# Made\n\nA made plugin.\n")

    metadata = PluginAnalyzer().analyze_plugin_directory(plugin)["metadata"]

    assert metadata["description"] == "A made plugin."


def test_an_undecodable_readme_is_skipped(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "README.md").write_bytes(b"# Made\n\n\xff\xfe not utf-8\n")

    analysis = PluginAnalyzer().analyze_plugin_directory(plugin)

    assert "description" not in analysis["metadata"]


def test_a_readme_that_cannot_be_opened_is_skipped(tmp_path):
    plugin = _plugin(tmp_path)
    (plugin / "README.md").mkdir()

    analysis = PluginAnalyzer().analyze_plugin_directory(plugin)

    assert "description" not in analysis["metadata"]


def test_another_error_is_not_hidden(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    (plugin / "README.md").write_text("# Made\n\nA made plugin.\n")

    def open_but_not_the_readme(path, *args, **kwargs):
        if str(path).endswith("README.md"):
            raise ValueError("not an I/O error")
        return builtins.open(path, *args, **kwargs)

    monkeypatch.setattr(
        plugin_migration_tool, "open", open_but_not_the_readme, raising=False
    )

    with pytest.raises(ValueError, match="not an I/O error"):
        PluginAnalyzer().analyze_plugin_directory(plugin)

"""A plugin whose code names a Compose file depends on docker-compose.

The analyzer lists the outside tools a plugin's Python files name. Compose
reads its file under the names ``compose.yml`` and ``compose.yaml``, so either
one names the tool, as ``docker-compose`` itself does.
"""

import pytest

from panther.tools.plugins.plugin_migration_tool import PluginAnalyzer


def _external_dependencies(tmp_path, text):
    plugin = tmp_path / "made"
    plugin.mkdir()
    (plugin / "made.py").write_text(f'VALUE = "{text}"\n', encoding="utf-8")
    return PluginAnalyzer().analyze_plugin_directory(plugin)["external_dependencies"]


@pytest.mark.parametrize("text", ["compose.yml", "compose.yaml", "docker-compose"])
def test_a_compose_file_or_the_tools_name_lists_docker_compose(tmp_path, text):
    assert "docker-compose" in _external_dependencies(tmp_path, text)


@pytest.mark.parametrize("text", ["compose.toml", "compose_yml", "compose"])
def test_another_name_does_not_list_docker_compose(tmp_path, text):
    assert _external_dependencies(tmp_path, text) == []

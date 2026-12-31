"""The plugin tool infers no type for an environments/ folder that names no subtype.

Only support modules live directly under ``environments/``; a folder there that
is neither ``network_environment`` nor ``execution_environment`` is no plugin.
The inference reads the whole path, so these folders and test names stay clear
of the other plugin folder names.
"""

import sys

import pytest

from panther.plugins.core.structures.plugin_type import PluginType
from panther.tools.plugins.plugin_migration_tool import PluginMigrationTool, create_cli


def _folder(root, relative):
    folder = root / "plugins" / relative
    folder.mkdir(parents=True)
    (folder / "helpers.py").write_text("VALUE = 1\n")
    return folder


def test_a_support_folder_has_no_type(tmp_path):
    folder = _folder(tmp_path, "environments/support")

    with pytest.raises(ValueError, match="Could not determine plugin type"):
        PluginMigrationTool().generate_manifest(folder)


@pytest.mark.parametrize(
    "subtype, expected",
    [
        ("network_environment", PluginType.NETWORK_ENVIRONMENT),
        ("execution_environment", PluginType.EXECUTION_ENVIRONMENT),
    ],
)
def test_a_subtype_folder_keeps_its_type(tmp_path, subtype, expected):
    folder = _folder(tmp_path, f"environments/{subtype}/made")

    assert PluginMigrationTool().generate_manifest(folder).type == expected


def test_validate_refuses_to_invent_a_type(tmp_path, monkeypatch, capsys):
    _folder(tmp_path, "environments/support")
    argv = ["panther-plugin-tool", "validate", "--path", str(tmp_path / "plugins")]
    monkeypatch.setattr(sys, "argv", argv + ["--plugin", "environments/support"])

    with pytest.raises(SystemExit) as exit_info:
        create_cli()

    assert exit_info.value.code == 1
    assert "Could not determine plugin type" in capsys.readouterr().out

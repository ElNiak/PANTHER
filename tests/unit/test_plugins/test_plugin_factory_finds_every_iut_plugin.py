"""PluginFactory finds a plugin's file in its package when metadata has no path."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import panther
import panther.plugins.core.plugin_factory as plugin_factory_module
from panther.core.exceptions.fast_fail import PluginLoadException
from panther.plugins.core.plugin_factory import PluginFactory

SHIPPED_IUTS = [
    ("frr_bgp", "bgp"),
    ("ping_pong", "minip"),
    ("aioquic", "quic"),
    ("lsquic", "quic"),
    ("mvfst", "quic"),
    ("picoquic", "quic"),
    ("picoquic_shadow", "quic"),
    ("quant", "quic"),
    ("quic_go", "quic"),
    ("quiche", "quic"),
    ("quinn", "quic"),
]

PLUGINS_ROOT = Path(panther.__file__).resolve().parent / "plugins"


def _create(name, plugin_type):
    plugin_manager = MagicMock()
    plugin_manager.get_plugin.return_value = SimpleNamespace(path=None)
    factory = PluginFactory(plugin_manager)
    with patch("panther.plugins.core.plugin_loader_utils.PluginManagerUtils") as utils:
        factory.create_service_manager(
            protocol=None,
            implementation=SimpleNamespace(name=name, type=plugin_type),
            implementation_dir=Path("/nonexistent"),
            service_config_to_test=MagicMock(),
        )
    return Path(utils.load_plugin_class.call_args.kwargs["plugin_path"])


def _shipped_file(name, protocol):
    iut_root = Path(panther.__file__).parent / "plugins" / "services" / "iut"
    return (iut_root / protocol / name / f"{name}.py").resolve()


@pytest.mark.parametrize("name, protocol", SHIPPED_IUTS)
def test_the_fallback_finds_each_shipped_iut(name, protocol, monkeypatch):
    monkeypatch.chdir(Path(panther.__file__).parents[1])

    assert _create(name, "iut").resolve() == _shipped_file(name, protocol)


@pytest.mark.parametrize("name, protocol", SHIPPED_IUTS)
def test_the_fallback_does_not_depend_on_the_working_directory(
    name, protocol, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)

    assert _create(name, "iut").resolve() == _shipped_file(name, protocol)


@pytest.mark.parametrize("plugin_type", ["tester", "testers"])
def test_the_fallback_searches_testers_under_the_package(
    plugin_type, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    expected = PLUGINS_ROOT / "services" / "testers" / "no_such" / "no_such.py"

    with pytest.raises(PluginLoadException) as raised:
        _create("no_such", plugin_type)

    assert str(expected) in str(raised.value)


@pytest.mark.parametrize(
    "name, kind",
    [
        ("docker_compose", "network_environment"),
        ("strace", "execution_environment"),
    ],
)
def test_the_fallback_finds_environments_under_the_package(
    name, kind, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    expected = PLUGINS_ROOT / "environments" / kind / name / f"{name}.py"

    assert _create(name, "environment").resolve() == expected.resolve()


def test_the_shipped_iut_list_names_every_iut_plugin_in_the_package():
    # SHIPPED_IUTS is written out so that each case names its IUT; this case
    # keeps it equal to the <protocol>/<name>/<name>.py files that discovery's
    # package scan reads, so the file's name holds when an IUT is added.
    from panther.plugins.core.plugin_discovery import is_skipped_plugin_folder

    found = sorted(
        (plugin.name, protocol.name)
        for protocol in (PLUGINS_ROOT / "services" / "iut").iterdir()
        if protocol.is_dir() and not is_skipped_plugin_folder(protocol.name)
        for plugin in protocol.iterdir()
        if not is_skipped_plugin_folder(plugin.name)
        and (plugin / f"{plugin.name}.py").is_file()
    )

    assert sorted(SHIPPED_IUTS) == found


def _plugins_root_at(monkeypatch, root):
    """Make the factory read its plugins folder under ``root``; return it."""
    monkeypatch.setattr(
        plugin_factory_module,
        "__file__",
        str(root / "plugins" / "core" / "plugin_factory.py"),
    )
    return root / "plugins"


@pytest.mark.parametrize("iut_folder", ["absent", "a file"])
def test_a_missing_iut_folder_reports_the_searched_paths(
    iut_folder, monkeypatch, tmp_path
):
    plugins_root = _plugins_root_at(monkeypatch, tmp_path)
    iut_root = plugins_root / "services" / "iut"
    if iut_folder == "a file":
        iut_root.parent.mkdir(parents=True)
        iut_root.write_text("")

    with pytest.raises(PluginLoadException) as raised:
        _create("picoquic", "iut")

    assert "Plugin file not found" in str(raised.value)
    assert "[Errno" not in str(raised.value)
    assert str(iut_root / "picoquic" / "picoquic.py") in str(raised.value)


def test_the_first_protocol_folder_in_sorted_order_wins(monkeypatch, tmp_path):
    plugins_root = _plugins_root_at(monkeypatch, tmp_path)
    for protocol in ["quic", "minip"]:
        plugin_folder = plugins_root / "services" / "iut" / protocol / "dup"
        plugin_folder.mkdir(parents=True)
        (plugin_folder / "dup.py").write_text("")
    # The folder lists its entries in reverse order, so only the search's own
    # sort puts minip first.
    iterdir = Path.iterdir
    monkeypatch.setattr(
        Path, "iterdir", lambda path: iter(sorted(iterdir(path), reverse=True))
    )

    found = _create("dup", "iut")

    assert (
        found.resolve()
        == (plugins_root / "services" / "iut" / "minip" / "dup" / "dup.py").resolve()
    )


@pytest.mark.parametrize("protocol", ["_hidden", "base", "utils"])
def test_a_protocol_folder_discovery_skips_is_not_searched(
    protocol, monkeypatch, tmp_path
):
    plugins_root = _plugins_root_at(monkeypatch, tmp_path)
    plugin_folder = plugins_root / "services" / "iut" / protocol / "hid"
    plugin_folder.mkdir(parents=True)
    (plugin_folder / "hid.py").write_text("")

    with pytest.raises(PluginLoadException) as raised:
        _create("hid", "iut")

    assert str(plugin_folder) not in str(raised.value)

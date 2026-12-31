"""The environment tutorial's Real examples menu lists the plugins that ship.

Menu 4 of the environment tutorial prints a folder tree of PANTHER's plugins.
The tree is read from the ``panther/plugins`` package folder by the rule plugin
discovery applies: a folder ``<name>`` that holds ``<name>.py``, under each
kind folder of ``plugin_creator.PLUGIN_KINDS`` (an IUT one protocol folder
deeper). The tests check that this names every plugin discovery imports and
no folder that registers nothing, such as an empty protocol placeholder or a
shared ``mixins`` package, and that the menu prints the tree three spaces in,
under its header and ``plugins/`` line. The menu's steps
send readers to the plugin module's docstring, where PANTHER's own plugins keep
their docs, rather than to a README file.
"""

from pathlib import Path

import pytest

from panther.plugins.core.plugin_discovery import PluginDiscovery
from panther.plugins.core.plugin_loader_utils import PluginManagerUtils
from panther.tools.plugins import plugin_creator
from panther.tools.plugins.environments.tutorials.tutorial import (
    EnvironmentPluginTutorial,
)

#: The line the tree starts from, printed before ``shipped_plugin_tree``'s lines.
TREE_ROOT_LINE = "   plugins/"

#: The indentation every printed tree line carries before its own.
TREE_LINE_PREFIX = "   "

#: The header line the menu prints just above ``TREE_ROOT_LINE``.
TREE_HEADER_LINE = "📂 Plugins that ship with PANTHER (read from panther/plugins):"


def printed_paths(capsys):
    """Run menu 4 and read the folder tree it prints as paths.

    Each line's path is rebuilt from its indentation, two spaces per level
    below ``plugins/``, so a plugin and an IUT protocol folder of the same name
    (``protocols/client_server/quic/`` and ``services/iut/quic/``) stay apart.

    Args:
        capsys: pytest's captured output.

    Returns:
        list[str]: One path per line below ``plugins/``, in printed order,
        relative to the plugin root: ``<type>s/``, ``<type>s/<kind>/`` and so
        on, each folder ending in ``/``; the line a kind folder without a
        plugin shows is ``<type>s/<kind>/(no plugin ships yet)``.
    """
    EnvironmentPluginTutorial().show_examples()
    lines = capsys.readouterr().out.splitlines()
    start = lines.index(TREE_ROOT_LINE)
    parents = []
    paths = []
    for line in lines[start + 1 :]:
        body = line[len(TREE_LINE_PREFIX) :]
        name = body.lstrip(" ")
        depth = (len(body) - len(name)) // 2 - 1
        parents = parents[:depth]
        paths.append("".join(parents) + name)
        if name.endswith("/"):
            parents.append(name)
    return paths


def leaf_folders(paths):
    """Keep the folders of a printed tree that have nothing printed under them.

    Args:
        paths: A printed tree, as ``printed_paths`` returns it.

    Returns:
        list[str]: Each folder path that no later path extends, sorted.
    """
    return sorted(
        path
        for path in paths
        if path.endswith("/")
        and not any(other.startswith(path) and other != path for other in paths)
    )


def folders_discovery_imports(monkeypatch):
    """Run plugin discovery's scan and record the plugin folders it imports.

    The module loader is replaced by a recorder, so nothing is imported.

    Args:
        monkeypatch: pytest's monkeypatch fixture.

    Returns:
        list[str]: Each imported plugin file's folder, relative to the plugin
        root and ending in ``/``, sorted.
    """
    imported = []
    monkeypatch.setattr(
        PluginManagerUtils,
        "load_module_from_file",
        staticmethod(lambda file_path, module_name=None: imported.append(file_path)),
    )
    PluginDiscovery().scan_and_import_plugins()
    root = plugin_creator.CHECKOUT_PLUGIN_ROOT.resolve()
    return sorted(
        f"{Path(file_path).resolve().parent.relative_to(root).as_posix()}/"
        for file_path in imported
    )


def make_plugin(root, relative):
    """Create a plugin folder that holds its ``<name>.py``.

    Args:
        root: The plugin root.
        relative: The plugin folder, relative to the root.
    """
    folder = root / relative
    folder.mkdir(parents=True)
    (folder / f"{folder.name}.py").write_text("")


def test_show_examples_names_plugins_the_fixed_tree_left_out(capsys):
    """Plugins that ship under every kind folder appear at their own path."""
    paths = printed_paths(capsys)

    for path in [
        "protocols/client_server/bgp/",
        "services/iut/bgp/frr_bgp/",
        "services/iut/minip/ping_pong/",
        "services/iut/quic/picoquic/",
        "services/iut/quic/picoquic_shadow/",
        "services/iut/quic/quiche/",
        "services/iut/quic/mvfst/",
        "services/iut/quic/quant/",
        "environments/execution_environment/gdb/",
        "environments/execution_environment/gperf_heap/",
        "environments/execution_environment/iterations/",
    ]:
        assert path in paths, path


def test_show_examples_lists_exactly_the_folders_discovery_imports(capsys, monkeypatch):
    """The tree's plugins are the plugin folders discovery's own scan imports."""
    expected = folders_discovery_imports(monkeypatch)

    assert expected
    assert leaf_folders(printed_paths(capsys)) == expected


def test_show_examples_lists_no_folder_that_registers_nothing(capsys):
    """Placeholders and shared packages stay out; real plugins stay in."""
    paths = printed_paths(capsys)

    for path in [
        "protocols/client_server/http/",
        "protocols/peer_to_peer/bittorrent/",
        "services/iut/http/",
        "environments/network_environment/mixins/",
    ]:
        assert path not in paths, path
    for path in [
        "protocols/client_server/quic/",
        "environments/network_environment/docker_compose/",
    ]:
        assert path in paths, path


@pytest.mark.parametrize(
    "development_mode", [True, False], ids=["checkout", "installed"]
)
def test_shipped_plugin_tree_reads_the_package_folder_in_order(
    development_mode, monkeypatch, tmp_path
):
    """The tree is the package folder's, sorted and nested, in either mode.

    An installed PANTHER keeps the user's own plugins elsewhere, so the tree
    still reads the package folder. A shared or skipped folder, a folder with
    no ``<name>.py`` and an IUT protocol folder with no plugin stay out; a
    missing kind folder is left out and an empty one says no plugin ships.
    A type's kind folders keep ``plugin_creator.PLUGIN_KINDS``' order
    (network_environment before execution_environment). Folders are listed
    in reverse name order here, so the names are sorted whatever order the
    host's file system lists them in.
    """
    root = tmp_path / "plugins"
    for relative in [
        "environments/network_environment/zeta",
        "environments/network_environment/alpha",
        "environments/network_environment/mixins",
        "environments/execution_environment/gdb",
        "protocols/client_server/quic",
        "protocols/client_server/base",
        "services/iut/quic/picoquic",
        "services/iut/quic/aioquic",
        "services/iut/_private/hidden",
    ]:
        make_plugin(root, relative)
    for relative in [
        "environments/network_environment/notes",
        "protocols/client_server/http",
        "protocols/peer_to_peer",
        "services/iut/http",
        "services/testers",
    ]:
        (root / relative).mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(plugin_creator, "CHECKOUT_PLUGIN_ROOT", root)
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: development_mode)
    list_folder = Path.iterdir
    monkeypatch.setattr(
        Path,
        "iterdir",
        lambda folder: iter(
            sorted(list_folder(folder), key=lambda p: p.name, reverse=True)
        ),
    )

    assert EnvironmentPluginTutorial().shipped_plugin_tree() == [
        "  environments/",
        "    network_environment/",
        "      alpha/",
        "      zeta/",
        "    execution_environment/",
        "      gdb/",
        "  protocols/",
        "    client_server/",
        "      quic/",
        "    peer_to_peer/",
        "      (no plugin ships yet)",
        "  services/",
        "    iut/",
        "      quic/",
        "        aioquic/",
        "        picoquic/",
        "    testers/",
        "      (no plugin ships yet)",
    ]


def test_a_plugin_type_whose_folder_is_missing_keeps_its_line(monkeypatch, tmp_path):
    """Each plugin type's line is listed even when its folder does not exist."""
    root = tmp_path / "plugins"
    root.mkdir()
    monkeypatch.setattr(plugin_creator, "CHECKOUT_PLUGIN_ROOT", root)

    assert EnvironmentPluginTutorial().shipped_plugin_tree() == [
        "  environments/",
        "  protocols/",
        "  services/",
    ]


def test_show_examples_prints_the_tree_three_spaces_in_under_its_header(capsys):
    """The menu prints its header, ``plugins/``, then each tree line three spaces in."""
    tutorial = EnvironmentPluginTutorial()
    tutorial.show_examples()
    lines = capsys.readouterr().out.splitlines()
    start = lines.index(TREE_ROOT_LINE)

    assert lines[start - 1] == TREE_HEADER_LINE
    assert lines[start + 1 :] == [
        TREE_LINE_PREFIX + line for line in tutorial.shipped_plugin_tree()
    ]


def test_show_examples_does_not_send_readers_to_a_readme(capsys):
    """The steps point at the plugin module's docstring, not a README."""
    EnvironmentPluginTutorial().show_examples()
    lines = capsys.readouterr().out.splitlines()
    start = lines.index("💡 To explore these examples:")

    assert lines[start + 1 : start + 6] == [
        "   1. Navigate to the plugin directory",
        "   2. Read the plugin module's docstring (plugins keep their docs in code)",
        "   3. Examine the implementation files",
        "   4. Study the configuration schemas",
        "   5. Review the Docker integration",
    ]
    assert "README.md" not in "\n".join(lines)

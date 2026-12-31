"""The protocol tutorial names the protocol plugins PANTHER ships and their files.

Its examples are read from each protocol kind's folder under the checkout's
``panther/plugins/protocols``. A folder there is a protocol plugin when it holds
the ``<name>.py`` that registers it; a placeholder folder without one is not
listed. The files it names are the ones those plugins have, and it calls optional
what not every one of them has.
"""

import re

from panther.plugins.core.plugin_decorators import get_protocol_plugins
from panther.plugins.core.plugin_discovery import PluginDiscovery
from panther.tools.plugins import plugin_creator
from panther.tools.plugins.protocols.tutorials.tutorial import ProtocolPluginTutorial

PROTOCOLS = plugin_creator.CHECKOUT_PLUGIN_ROOT / "protocols"


def examples(capsys, tutorial=None):
    """Return the lines of the tutorial's list of existing protocol plugins.

    Args:
        capsys: The capture of what is printed.
        tutorial: The tutorial to ask, or None for one of the checkout's plugins.

    Returns:
        The lines, without the space around them.
    """
    capsys.readouterr()
    (tutorial or ProtocolPluginTutorial()).display_existing_examples()
    return [line.strip() for line in capsys.readouterr().out.splitlines()]


def shipped_protocols():
    """Return the metadata of each protocol PANTHER registers, by ``kind/name``."""
    PluginDiscovery().discover_plugins(force_refresh=True)
    return {
        f"{metadata['type']}/{metadata['name']}": metadata
        for owner, metadata in get_protocol_plugins().values()
        if owner.__module__.startswith("panther.plugins.protocols.")
    }


def test_the_listing_names_the_registered_protocols_alone(capsys):
    """The list holds each protocol PANTHER registers, and no placeholder."""
    lines = examples(capsys)
    listed = {line[2:].rstrip("/") for line in lines if re.fullmatch(r"- \S+/", line)}

    shipped = shipped_protocols()
    assert "client_server/quic" in shipped
    assert listed == set(shipped)
    assert "(no protocol plugins found in the plugins directory)" not in lines


def test_the_overview_calls_the_schema_optional(capsys):
    """Some protocols register a schema for their parameters, and some do not."""
    schemas = [metadata["config_schema"] for metadata in shipped_protocols().values()]
    assert any(schemas) and not all(schemas)

    ProtocolPluginTutorial().display_overview()
    [line] = [
        line
        for line in capsys.readouterr().out.splitlines()
        if "configuration schema" in line
    ]
    assert "optionally" in line.lower()


def test_the_key_files_are_in_every_listed_plugin(capsys):
    """Each file called a key file is in each protocol plugin's folder."""
    lines = examples(capsys)
    folders = [line[2:] for line in lines if re.fullmatch(r"- \S+/", line)]
    files = [line.split()[1] for line in lines if re.match(r"- \S+\.py ", line)]

    assert folders and "<name>.py" in files
    assert [
        folder + file
        for folder in folders
        for file in files
        if not (
            PROTOCOLS / folder / file.replace("<name>", folder.split("/")[1])
        ).is_file()
    ] == []
    [registering] = [line for line in lines if "registration" in line]
    assert registering.startswith("- <name>.py ")


def test_folders_that_are_no_plugin_are_left_out(tmp_path, capsys):
    """Without a plugin's file, or with a name discovery skips, none is listed."""
    kind = tmp_path / "protocols" / "client_server"
    for folder, file in (("empty", "__init__.py"), ("tests", "tests.py")):
        (kind / folder).mkdir(parents=True)
        (kind / folder / file).touch()
    tutorial = ProtocolPluginTutorial()
    tutorial.plugins_dir = tmp_path

    lines = examples(capsys, tutorial)
    assert "(no protocol plugins found in the plugins directory)" in lines

    (kind / "real").mkdir()
    (kind / "real" / "real.py").touch()
    lines = examples(capsys, tutorial)
    assert [line for line in lines if line.startswith("- client_server/")] == [
        "- client_server/real/"
    ]

"""A plugin that ``panther create plugin`` writes is one that discovery finds.

Without --output-dir, a plugin of each kind is written into the folder plugin
discovery scans for that kind: ``<type>s/<kind>/[<protocol>/]<name>/<name>.py``,
under ``panther/plugins`` in a checkout and under ``~/.panther/plugins`` when
installed. Its base file registers its class as that kind. An IUT whose protocol
folder discovery would skip is refused, by the command and by ``create_plugin``,
and nothing is written; so is a plugin whose name another plugin has, of its
kind or of another. Only a protocol that is registered as a protocol, as the
shipped ones are, leaves its name free. With --output-dir the protocol names no
folder and no name is looked up, so each is created there, with a warning when
discovery skips the folder that receives it.

Every case points HOME and the checkout's plugin folder into ``tmp_path``, so
nothing is written into the source tree or the real home folder. Discovery
runs in a child Python, so the plugins it imports and registers, and the plugin
manager singleton, stay in that child.
"""

import ast
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import panther
from panther.cli.core.main import cli
from panther.tools.plugins import plugin_creator

# argv[1] is "installed" or "checkout": the mode is_development_mode reports.
# argv[2] is the panther_dir a checkout's discovery reads, or "" for the default.
CHILD = """
import importlib
import json
import sys
from pathlib import Path
from unittest import mock

import panther

plugin_creator = importlib.import_module("panther.tools.plugins.plugin_creator")
manager_module = importlib.import_module("panther.config.core.manager")

checkout = sys.argv[1] == "checkout"
kwargs = {"panther_dir": Path(sys.argv[2])} if sys.argv[2] else {}
with mock.patch.object(plugin_creator, "is_development_mode", return_value=checkout):
    manager = manager_module.ConfigurationManager(**kwargs)
plugins = manager.plugin_discovery.discover_plugins(force_refresh=True)
found = {
    name: str(getattr(meta.type, "value", meta.type)) for name, meta in plugins.items()
}
print("RESULT " + json.dumps({"panther": panther.__file__, "plugins": found}))
"""

# Each kind's plugin, the create arguments after its name, and the folder it
# lands in under the plugin root.
KINDS = [
    (
        "made_iut",
        ["service", "--kind", "iut", "--protocol", "quic"],
        "services/iut/quic",
    ),
    ("made_tester", ["service", "--kind", "tester"], "services/testers"),
    (
        "made_net",
        ["environment", "--kind", "network_environment"],
        "environments/network_environment",
    ),
    (
        "made_exec",
        ["environment", "--kind", "execution_environment"],
        "environments/execution_environment",
    ),
    ("made_cs", ["protocol", "--kind", "client_server"], "protocols/client_server"),
    ("made_p2p", ["protocol", "--kind", "peer_to_peer"], "protocols/peer_to_peer"),
]

REGISTERED_AS = {
    "made_iut": "iut",
    "made_tester": "tester",
    "made_net": "network_environment",
    "made_exec": "execution_environment",
    "made_cs": "protocol",
    "made_p2p": "protocol",
}

# Protocol names whose folder discovery skips: one by its exact name, one by
# its leading underscore.
SKIPPED_PROTOCOLS = ["tests", "_quic"]

# A new plugin's name and create arguments, then the kind and the folder of a
# plugin of another type that has the name. Discovery enters any folder under
# environments, so the last one's kind is one the command does not write.
TAKEN_NAMES = [
    (
        "picoquic",
        ["service", "--kind", "tester"],
        "iut",
        "services/iut/quic/picoquic",
    ),
    (
        "panther_ivy",
        ["service", "--protocol", "quic"],
        "tester",
        "services/testers/panther_ivy",
    ),
    (
        "docker_compose",
        ["service", "--kind", "tester"],
        "network_environment",
        "environments/network_environment/docker_compose",
    ),
    ("picoquic", ["environment"], "iut", "services/iut/quic/picoquic"),
    ("picoquic", ["protocol"], "iut", "services/iut/quic/picoquic"),
    (
        "strace",
        ["environment"],
        "execution_environment",
        "environments/execution_environment/strace",
    ),
    ("probe", ["protocol"], "my_kind", "environments/my_kind/probe"),
]

# A protocol's base file as the shipped ones are written, and one as the
# command writes it.
PROTOCOL = (
    "from panther.plugins.core.plugin_decorators import register_protocol\n\n\n"
    '@register_protocol(name="shipped")\nclass Shipped:\n    pass\n'
)
CREATED_PROTOCOL = PROTOCOL.replace("register_protocol", "register_plugin")

# The last words of the reason a skipped folder gives.
NEVER_REGISTERED = "would never be registered"


@pytest.fixture
def messages(monkeypatch):
    """Record the CLI's info messages, which go to a logger, not to Click."""
    recorded = []
    create_command = importlib.import_module("panther.cli.commands.create")
    monkeypatch.setattr(create_command, "info_message", recorded.append)
    return recorded


@pytest.fixture
def roots(tmp_path, monkeypatch):
    """Return the temporary HOME and checkout root this case writes under."""
    home = tmp_path / "home"
    home.mkdir()
    checkout = tmp_path / "checkout"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        plugin_creator, "CHECKOUT_PLUGIN_ROOT", checkout / "panther" / "plugins"
    )
    return {"home": home, "checkout": checkout}


def create(name, args, *mode):
    """Run ``panther create plugin`` for ``name``.

    Args:
        name: The plugin's name.
        args: The plugin type, then the options after the name.
        mode: ``--dev-mode`` or ``--production-mode``.

    Returns:
        The Click result.
    """
    plugin_type, *options = args
    return CliRunner().invoke(
        cli, ["create", "plugin", plugin_type, name, *options, *mode]
    )


def write_plugin(plugin_root, relative, text="# shipped\n"):
    """Write a plugin's base file under a plugin root.

    Args:
        plugin_root: The folder that holds the plugin folder of every type.
        relative: The plugin's folder under the plugin root.
        text: The base file's text.

    Returns:
        The plugin's folder.
    """
    folder = plugin_root / relative
    folder.mkdir(parents=True)
    (folder / f"{folder.name}.py").write_text(text)
    return folder


def ship(roots, relative, text="# shipped\n"):
    """Write a base file into the checkout's plugin folder, as a shipped plugin.

    Args:
        roots: The case's temporary roots.
        relative: The plugin's folder under the plugin root.
        text: The base file's text.

    Returns:
        The plugin's folder.
    """
    return write_plugin(roots["checkout"] / "panther" / "plugins", relative, text)


def tree(roots):
    """List every path under the case's temporary roots.

    Args:
        roots: The case's temporary roots.

    Returns:
        The paths, in order.
    """
    return sorted(path for root in roots.values() for path in root.rglob("*"))


def deny(monkeypatch, method, denied):
    """Make one ``Path`` method raise ``PermissionError`` for one path.

    Args:
        monkeypatch: The case's monkeypatch fixture.
        method: The method's name.
        denied: The path it cannot read; every other path is read as before.
    """
    real = getattr(Path, method)

    def read(path, *args, **kwargs):
        if path == denied:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, read)


def discover_in_child(home: Path, mode: str, panther_dir: str = "") -> dict:
    """Run discovery in a child Python whose HOME is ``home``.

    Args:
        home: The child's home folder.
        mode: ``"installed"`` or ``"checkout"``.
        panther_dir: The folder whose ``panther/plugins`` a checkout reads.

    Returns:
        The child's ``panther.__file__`` and each plugin found, with its type.
    """
    env = dict(os.environ)
    env["HOME"] = str(home)
    # The child must import this same PANTHER tree, not an editable install.
    env["PYTHONPATH"] = str(Path(panther.__file__).resolve().parents[1])
    completed = subprocess.run(
        [sys.executable, "-c", CHILD, mode, panther_dir],
        capture_output=True,
        text=True,
        env=env,
        cwd=home,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    (line,) = [
        out for out in completed.stdout.splitlines() if out.startswith("RESULT ")
    ]
    return json.loads(line[len("RESULT ") :])


def test_a_plugin_of_every_kind_created_in_a_checkout_is_discovered(roots):
    plugin_root = roots["checkout"] / "panther" / "plugins"
    for name, args, folder in KINDS:
        result = create(name, args, "--dev-mode")
        assert result.exit_code == 0, result.output
        assert (plugin_root / folder / name / f"{name}.py").is_file()

    found = discover_in_child(roots["home"], "checkout", str(roots["checkout"]))

    assert Path(found["panther"]).resolve() == Path(panther.__file__).resolve()
    assert {name: found["plugins"].get(name) for name in REGISTERED_AS} == REGISTERED_AS


def test_an_installed_panther_discovers_a_plugin_created_under_home(roots):
    result = create("made_iut", KINDS[0][1], "--production-mode")
    plugin_dir = (
        roots["home"] / ".panther" / "plugins" / "services" / "iut" / "quic"
    ) / "made_iut"

    assert result.exit_code == 0, result.output
    assert (plugin_dir / "made_iut.py").is_file()
    assert not (roots["checkout"]).exists()

    found = discover_in_child(roots["home"], "installed")

    assert found["plugins"].get("made_iut") == "iut"
    assert "picoquic" in found["plugins"]


def test_the_printed_next_step_names_the_plugin_folder(roots, messages):
    result = create("made_tester", KINDS[1][1], "--dev-mode")
    plugin_dir = (
        roots["checkout"] / "panther" / "plugins" / "services" / "testers"
    ) / "made_tester"

    assert result.exit_code == 0, result.output
    assert f"  1. Navigate to plugin directory: cd {plugin_dir}" in messages


def test_a_subplugin_finds_its_plugin_in_the_kind_folder(roots, messages):
    create("made_tester", KINDS[1][1], "--dev-mode")
    plugin_dir = (
        roots["checkout"] / "panther" / "plugins" / "services" / "testers"
    ) / "made_tester"

    result = CliRunner().invoke(
        cli, ["create", "subplugin", "service", "made_tester", "iut", "--dev-mode"]
    )

    assert result.exit_code == 0, result.output
    assert (plugin_dir / "iut" / "__init__.py").is_file()
    subplugin_dir = plugin_dir / "iut"
    assert f"  1. Navigate to subplugin directory: cd {subplugin_dir}" in messages


def test_an_iut_needs_a_protocol_without_an_output_dir(roots):
    result = create("made_iut", ["service", "--kind", "iut"], "--dev-mode")

    assert result.exit_code == 2, result.output
    assert "needs a protocol" in result.output
    assert not roots["checkout"].exists()


@pytest.mark.parametrize("protocol", SKIPPED_PROTOCOLS)
def test_create_plugin_refuses_a_protocol_folder_that_discovery_skips(
    roots, capsys, protocol
):
    created = plugin_creator.create_plugin(
        "service", "probe", in_development_mode=True, kind="iut", protocol=protocol
    )

    out = capsys.readouterr().out
    assert created is False
    assert "Invalid protocol name: " in out
    assert f"skips a folder named {protocol!r}" in out
    assert not roots["checkout"].exists()


@pytest.mark.parametrize("mode", ["--dev-mode", "--production-mode"])
@pytest.mark.parametrize("protocol", SKIPPED_PROTOCOLS)
def test_the_command_refuses_a_protocol_folder_that_discovery_skips(
    roots, protocol, mode
):
    result = create("probe", ["service", "--protocol", protocol], mode)

    assert result.exit_code == 2, result.output
    assert "Invalid protocol name: " in result.output
    assert f"skips a folder named {protocol!r}" in result.output
    assert not roots["checkout"].exists()
    assert list(roots["home"].iterdir()) == []


@pytest.mark.parametrize("protocol", SKIPPED_PROTOCOLS)
def test_an_output_dir_takes_a_protocol_that_discovery_skips_as_a_folder(
    roots, tmp_path, protocol
):
    """The protocol names no folder there: the plugin only names it."""
    out = tmp_path / "out"

    result = create(
        "probe",
        ["service", "--protocol", protocol, "--output-dir", str(out)],
        "--dev-mode",
    )

    assert result.exit_code == 0, result.output
    assert NEVER_REGISTERED not in result.output
    base = (out / "probe" / "probe.py").read_text()
    assert f'supported_protocols=["{protocol}"]' in base
    assert not roots["checkout"].exists()


@pytest.mark.parametrize("protocol", SKIPPED_PROTOCOLS)
def test_create_plugin_takes_a_skipped_protocol_with_an_output_dir(
    roots, tmp_path, protocol
):
    created = plugin_creator.create_plugin(
        "service",
        "probe",
        in_development_mode=True,
        kind="iut",
        protocol=protocol,
        output_dir=str(tmp_path / "out"),
    )

    base = tmp_path / "out" / "probe" / "probe.py"
    assert created is True
    assert f'supported_protocols=["{protocol}"]' in base.read_text()
    assert not roots["checkout"].exists()


@pytest.mark.parametrize("simulated", [False, True])
def test_a_protocol_that_opens_a_skipped_folder_in_another_case_is_refused(
    roots, tmp_path, monkeypatch, simulated
):
    """On a disk that ignores case ``Tests`` would land in the skipped ``tests``.

    The simulated case answers as such a disk does, on any disk.
    """
    if simulated:
        monkeypatch.setattr(
            Path, "samefile", lambda a, b: str(a).lower() == str(b).lower()
        )
    else:
        (tmp_path / "case").mkdir()
        if not (tmp_path / "CASE").exists():
            pytest.skip("this disk tells names apart by their case")
    skipped = roots["checkout"] / "panther" / "plugins" / "services" / "iut" / "tests"
    skipped.mkdir(parents=True)

    result = create("probe", ["service", "--protocol", "Tests"], "--dev-mode")

    assert result.exit_code == 2, result.output
    assert "name: 'Tests' opens the existing folder 'tests'; " in result.output
    assert [path.name for path in skipped.parent.iterdir()] == ["tests"]
    assert list(skipped.iterdir()) == []


def test_a_skipped_protocol_is_refused_beside_its_folder_in_another_case(roots):
    """The typed name is refused by itself, whatever folder it would open."""
    iut = roots["checkout"] / "panther" / "plugins" / "services" / "iut"
    (iut / "Tests").mkdir(parents=True)

    result = create("probe", ["service", "--protocol", "tests"], "--dev-mode")

    assert result.exit_code == 2, result.output
    assert "skips a folder named 'tests'" in result.output
    assert list((iut / "Tests").iterdir()) == []


def test_a_protocol_named_as_a_skipped_folder_but_for_its_case_is_created(roots):
    """With no ``tests`` folder there, ``Tests`` is a folder discovery reads."""
    result = create("probe", ["service", "--protocol", "Tests"], "--dev-mode")

    iut = roots["checkout"] / "panther" / "plugins" / "services" / "iut"
    assert result.exit_code == 0, result.output
    assert [path.name for path in iut.iterdir()] == ["Tests"]
    assert (iut / "Tests" / "probe" / "probe.py").is_file()


@pytest.mark.parametrize("mode", ["--dev-mode", "--production-mode"])
def test_the_command_refuses_the_name_of_a_shipped_iut(roots, monkeypatch, mode):
    """Discovery keeps one of two iuts of one name, whatever their protocols.

    An installed package finds the shipped one outside the folder it writes to.
    """
    monkeypatch.setattr(
        plugin_creator, "is_development_mode", lambda: mode == "--dev-mode"
    )
    shipped = ship(roots, "services/iut/quic/picoquic")

    result = create("picoquic", ["service", "--protocol", "minip"], mode)

    assert result.exit_code == 2, result.output
    assert f"'picoquic' is taken by the iut plugin at {shipped}" in result.output
    assert [path.name for path in shipped.parents[1].iterdir()] == ["quic"]
    assert list(roots["home"].iterdir()) == []


@pytest.mark.parametrize("mode", ["--production-mode", "--dev-mode"])
def test_an_installed_panther_refuses_the_name_of_an_iut_of_the_users_own(
    roots, monkeypatch, mode
):
    """Discovery reads the user's folder there, wherever the new plugin goes."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    first = create("probe", ["service", "--protocol", "quic"])
    iut = roots["home"] / ".panther" / "plugins" / "services" / "iut"

    second = create("probe", ["service", "--protocol", "minip"], mode)

    assert first.exit_code == 0, first.output
    assert second.exit_code == 2, second.output
    assert str(iut / "quic" / "probe") in second.output
    assert [path.name for path in iut.iterdir()] == ["quic"]
    assert not roots["checkout"].exists()


def test_an_installed_panther_refuses_the_name_of_a_shipped_tester(roots, monkeypatch):
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    shipped = ship(roots, "services/testers/panther_ivy")

    result = create("panther_ivy", KINDS[1][1])

    assert result.exit_code == 2, result.output
    assert f"is taken by the tester plugin at {shipped}" in result.output
    assert list(roots["home"].iterdir()) == []


def test_create_plugin_refuses_the_name_of_a_shipped_iut(roots, capsys):
    shipped = ship(roots, "services/iut/quic/picoquic")

    created = plugin_creator.create_plugin(
        "service", "picoquic", in_development_mode=True, protocol="minip"
    )

    assert created is False
    assert str(shipped) in capsys.readouterr().out
    assert [path.name for path in shipped.parents[1].iterdir()] == ["quic"]


def test_an_output_dir_takes_the_name_of_a_shipped_iut(roots, tmp_path):
    ship(roots, "services/iut/quic/picoquic")
    out = tmp_path / "out"

    result = create(
        "picoquic",
        ["service", "--protocol", "minip", "--output-dir", str(out)],
        "--dev-mode",
    )

    assert result.exit_code == 0, result.output
    assert (out / "picoquic" / "picoquic.py").is_file()


def test_force_writes_into_the_plugins_own_folder_beside_a_namesake(roots):
    """The plugin's own folder is refused, or --force writes it, as with no namesake."""
    ship(roots, "services/iut/quic/probe")
    own = ship(roots, "services/iut/minip/probe")
    args = ["service", "--protocol", "minip"]

    plain = create("probe", args, "--dev-mode")
    kept = (own / "probe.py").read_text()
    forced = create("probe", [*args, "--force"], "--dev-mode")

    assert plain.exit_code == 1, plain.output
    assert "Plugin already exists" in plain.output
    assert kept == "# shipped\n"
    assert forced.exit_code == 0, forced.output
    assert 'supported_protocols=["minip"]' in (own / "probe.py").read_text()


@pytest.mark.parametrize("force", [[], ["--force"]])
@pytest.mark.parametrize(
    "args,folder",
    [
        (["service", "--protocol", "minip"], "services/iut/minip"),
        (["service", "--kind", "tester"], "services/testers"),
    ],
    ids=["same kind", "another kind"],
)
def test_a_folder_without_a_base_file_does_not_free_a_taken_name(
    roots, args, folder, force
):
    """That folder is no plugin yet, so a base file in it would be a second one."""
    shipped = ship(roots, "services/iut/quic/picoquic")
    stray = roots["checkout"] / "panther" / "plugins" / folder / "picoquic"
    (stray / "__pycache__").mkdir(parents=True)

    result = create("picoquic", [*args, *force], "--dev-mode")

    assert result.exit_code == 2, result.output
    assert f"'picoquic' is taken by the iut plugin at {shipped}" in result.output
    assert [path.name for path in stray.iterdir()] == ["__pycache__"]


def test_a_folder_without_a_base_file_is_written_by_force_when_its_name_is_free(roots):
    iut = roots["checkout"] / "panther" / "plugins" / "services" / "iut"
    stray = iut / "minip" / "probe"
    stray.mkdir(parents=True)
    args = ["service", "--protocol", "minip"]

    plain = create("probe", args, "--dev-mode")
    kept = list(stray.iterdir())
    forced = create("probe", [*args, "--force"], "--dev-mode")

    assert plain.exit_code == 1, plain.output
    assert "Plugin already exists" in plain.output
    assert kept == []
    assert forced.exit_code == 0, forced.output
    assert (stray / "probe.py").is_file()


@pytest.mark.parametrize(
    "existing",
    [
        "services/iut/tests/probe",
        "services/iut/quic/_old/probe",
        "services/iut/quic/Probe",
    ],
)
def test_a_name_no_iut_is_registered_under_is_free(roots, existing):
    """A folder discovery skips and a name in another case take no name."""
    ship(roots, existing)

    result = create("probe", ["service", "--protocol", "minip"], "--dev-mode")

    iut = roots["checkout"] / "panther" / "plugins" / "services" / "iut"
    assert result.exit_code == 0, result.output
    assert (iut / "minip" / "probe" / "probe.py").is_file()


def test_a_folder_without_a_base_file_takes_no_name(roots):
    shipped = ship(roots, "services/iut/quic/probe")
    (shipped / "probe.py").rename(shipped / "helpers.py")

    result = create("probe", ["service", "--protocol", "minip"], "--dev-mode")

    assert result.exit_code == 0, result.output


def test_a_base_file_that_cannot_be_checked_takes_no_name(roots, monkeypatch):
    """Discovery cannot import it either, so the creation goes on."""
    locked = ship(roots, "services/iut/quic/probe") / "probe.py"
    deny(monkeypatch, "exists", locked)

    created = plugin_creator.create_plugin(
        "service", "probe", in_development_mode=True, protocol="minip"
    )

    assert created is True
    assert (locked.parents[2] / "minip" / "probe" / "probe.py").is_file()


def test_a_protocol_folder_that_cannot_be_listed_takes_no_name(roots, monkeypatch):
    locked = ship(roots, "services/iut/http/probe").parent
    deny(monkeypatch, "iterdir", locked)

    created = plugin_creator.create_plugin(
        "service", "probe", in_development_mode=True, protocol="minip"
    )

    assert created is True
    assert (locked.parent / "minip" / "probe" / "probe.py").is_file()


def test_an_entry_that_cannot_be_checked_frees_no_name_beside_it(
    roots, monkeypatch, capsys
):
    shipped = ship(roots, "services/iut/quic/picoquic")
    locked = shipped.with_name("locked")
    locked.mkdir()
    deny(monkeypatch, "is_dir", locked)

    created = plugin_creator.create_plugin(
        "service", "picoquic", in_development_mode=True, protocol="minip"
    )

    assert created is False
    assert f"is taken by the iut plugin at {shipped}" in capsys.readouterr().out
    assert [path.name for path in shipped.parents[1].iterdir()] == ["quic"]


@pytest.mark.parametrize("mode", ["--dev-mode", "--production-mode"])
@pytest.mark.parametrize("name,args,taken_by,existing", TAKEN_NAMES)
def test_the_command_refuses_the_name_of_a_plugin_of_another_kind(
    roots, monkeypatch, name, args, taken_by, existing, mode
):
    """Discovery finds a plugin by its name alone, whatever its kind."""
    monkeypatch.setattr(
        plugin_creator, "is_development_mode", lambda: mode == "--dev-mode"
    )
    shipped = ship(roots, existing)
    before = tree(roots)

    result = create(name, args, mode)

    assert result.exit_code == 2, result.output
    taken = f"{name!r} is taken by the {taken_by} plugin at {shipped}: "
    assert taken in result.output
    assert "two types (" in result.output
    assert tree(roots) == before


def test_an_installed_panther_refuses_the_name_of_a_shipped_environment(
    roots, monkeypatch
):
    """The new folder is not the shipped one's, yet one would replace the other."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    shipped = ship(roots, "environments/network_environment/docker_compose")

    result = create("docker_compose", ["environment"])

    assert result.exit_code == 2, result.output
    assert f"taken by the network_environment plugin at {shipped}: " in result.output
    assert "tells network_environment plugins apart by their name" in result.output
    assert list(roots["home"].iterdir()) == []


def test_a_checkout_says_that_its_own_environment_already_exists(roots):
    ship(roots, "environments/network_environment/docker_compose")

    result = create("docker_compose", ["environment"], "--dev-mode")

    assert result.exit_code == 1, result.output
    assert "Plugin already exists" in result.output


@pytest.mark.parametrize("mode", ["--dev-mode", "--production-mode"])
def test_the_command_refuses_the_name_of_a_protocol_it_wrote(roots, monkeypatch, mode):
    """That protocol is registered as a plugin, as every other kind is."""
    monkeypatch.setattr(
        plugin_creator, "is_development_mode", lambda: mode == "--dev-mode"
    )
    first = create("made", ["protocol"], mode)
    before = tree(roots)

    tester = create("made", ["service", "--kind", "tester"], mode)
    protocol = create("made", ["protocol", "--kind", "peer_to_peer"], mode)

    assert first.exit_code == 0, first.output
    assert (tester.exit_code, protocol.exit_code) == (2, 2), protocol.output
    assert "'made' is taken by the client_server plugin at " in tester.output
    assert "two types (protocol and tester)" in tester.output
    assert "'made' is taken by the client_server plugin at " in protocol.output
    assert "tells protocol plugins apart by their name" in protocol.output
    assert tree(roots) == before


@pytest.mark.parametrize("mode", ["--dev-mode", "--production-mode"])
@pytest.mark.parametrize(
    "args",
    [
        ["service", "--kind", "tester"],
        ["service", "--protocol", "quic"],
        ["environment"],
        ["protocol", "--kind", "peer_to_peer"],
    ],
)
def test_the_name_of_a_shipped_protocol_is_free(roots, monkeypatch, args, mode):
    """The shipped protocols are registered apart from every other plugin."""
    monkeypatch.setattr(
        plugin_creator, "is_development_mode", lambda: mode == "--dev-mode"
    )
    ship(roots, "protocols/client_server/quic", PROTOCOL)

    result = create("quic", args, mode)

    assert result.exit_code == 0, result.output


def test_an_installed_panther_takes_a_protocol_named_as_the_shipped_one(
    roots, monkeypatch
):
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    ship(roots, "protocols/client_server/quic", PROTOCOL)

    result = create("quic", ["protocol"])

    written = roots["home"] / ".panther/plugins/protocols/client_server/quic"
    assert result.exit_code == 0, result.output
    assert (written / "quic.py").is_file()


def test_a_checkout_says_that_a_shipped_protocol_already_exists(roots):
    ship(roots, "protocols/client_server/quic", PROTOCOL)

    result = create("quic", ["protocol"], "--dev-mode")

    assert result.exit_code == 1, result.output
    assert "Plugin already exists" in result.output


def test_an_installed_panther_refuses_the_name_of_a_protocol_of_the_users_own(
    roots, monkeypatch
):
    """There the two would be one module, whichever decorator the protocol has."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    plugin_root = roots["home"] / ".panther" / "plugins"
    own = write_plugin(plugin_root, "protocols/client_server/foo", PROTOCOL)
    (own / "__init__.py").write_text("")
    before = tree(roots)

    result = create("foo", ["service", "--kind", "tester"])

    assert result.exit_code == 2, result.output
    assert f"'foo' is taken by the client_server plugin at {own}: " in result.output
    assert tree(roots) == before


@pytest.mark.parametrize(
    "text,exit_code",
    [
        ("@register_plugin(PluginType.PROTOCOL)\nclass Foo:\n    pass\n", 2),
        ("@core.register_plugin(PluginType.PROTOCOL)\nclass Foo:\n    pass\n", 2),
        ("if True:\n    @register_plugin(1)\n    class Foo:\n        pass\n", 2),
        ("# @register_plugin(PluginType.PROTOCOL)\n" + PROTOCOL, 0),
        ("@register_plugin(PluginType.PROTOCOL)\nclass Foo\n", 0),
        ("@register_plugin(1)\nclass Foo:\n    pass\n\0", 0),
    ],
    ids=["name", "attribute", "nested", "comment", "syntax error", "null byte"],
)
def test_the_decorator_tells_whether_a_checkouts_protocol_takes_its_name(
    roots, text, exit_code
):
    """A base file that does not parse registers nothing, so its name is free."""
    ship(roots, "protocols/client_server/foo", text)

    result = create("foo", ["service", "--kind", "tester"], "--dev-mode")

    assert result.exit_code == exit_code, result.output


def test_a_checkouts_protocol_that_cannot_be_read_takes_no_name(roots, monkeypatch):
    folder = ship(roots, "protocols/client_server/foo", CREATED_PROTOCOL)
    deny(monkeypatch, "read_bytes", folder / "foo.py")

    created = plugin_creator.create_plugin(
        "service", "foo", in_development_mode=True, kind="tester"
    )

    assert created is True


@pytest.mark.parametrize("error", [RecursionError, MemoryError])
def test_a_checkouts_protocol_nested_too_deeply_to_parse_takes_no_name(
    roots, monkeypatch, error
):
    """Which of the two the parser raises depends on the Python version."""
    folder = ship(roots, "protocols/client_server/foo", CREATED_PROTOCOL)
    deep = (folder / "foo.py").read_bytes()
    real = ast.parse

    def parse(source, *args, **kwargs):
        if source == deep:
            raise error()
        return real(source, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", parse)

    created = plugin_creator.create_plugin(
        "service", "foo", in_development_mode=True, kind="tester"
    )

    assert created is True


@pytest.mark.parametrize("linked", [".", "protocols", "protocols/client_server"])
def test_a_shipped_protocol_reached_through_a_link_leaves_its_name_free(
    roots, monkeypatch, linked
):
    """The user's plugin folder, or one inside it, is a link to the package's."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    ship(roots, "protocols/client_server/quic", PROTOCOL)
    link = roots["home"] / ".panther" / "plugins" / linked
    link.parent.mkdir(parents=True)
    target = roots["checkout"] / "panther" / "plugins" / linked
    link.symlink_to(target, target_is_directory=True)

    result = create("quic", ["service", "--kind", "tester"])

    assert result.exit_code == 0, result.output


def test_a_link_to_one_shipped_protocol_takes_its_name(roots, monkeypatch):
    """Discovery would load it and the new plugin as one module, ``quic.quic``."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    shipped = ship(roots, "protocols/client_server/quic", PROTOCOL)
    link = roots["home"] / ".panther/plugins/protocols/client_server/quic"
    link.parent.mkdir(parents=True)
    link.symlink_to(shipped, target_is_directory=True)

    result = create("quic", ["service", "--kind", "tester"])

    assert result.exit_code == 2, result.output
    assert f"is taken by the client_server plugin at {link}: " in result.output


@pytest.mark.parametrize(
    "linked",
    ["protocols", "protocols/client_server", "protocols/client_server/foo"],
)
def test_a_checkouts_protocol_behind_a_link_leaves_its_name_free(
    roots, tmp_path, linked
):
    """The link is in the checkout and leads to a folder outside it."""
    write_plugin(tmp_path / "elsewhere", "protocols/client_server/foo", PROTOCOL)
    link = roots["checkout"] / "panther" / "plugins" / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "elsewhere" / linked, target_is_directory=True)

    result = create("foo", ["service", "--kind", "tester"], "--dev-mode")

    assert result.exit_code == 0, result.output


def test_a_shipped_protocol_reached_through_two_links_leaves_its_name_free(
    roots, tmp_path, monkeypatch
):
    """The user's folder is a link to the package's, whose ``protocols`` is one too."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    write_plugin(tmp_path / "elsewhere", "protocols/client_server/quic", PROTOCOL)
    package = roots["checkout"] / "panther" / "plugins"
    package.mkdir(parents=True)
    (package / "protocols").symlink_to(
        tmp_path / "elsewhere" / "protocols", target_is_directory=True
    )
    (roots["home"] / ".panther").mkdir()
    (roots["home"] / ".panther" / "plugins").symlink_to(
        package, target_is_directory=True
    )

    result = create("quic", ["service", "--kind", "tester"])

    assert result.exit_code == 0, result.output


def test_a_free_protocol_does_not_hide_another_plugin_of_its_name(roots, monkeypatch):
    """The other plugin is found whether it lies in the same root or the next."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    ship(roots, "protocols/client_server/quic", PROTOCOL)
    second = ship(roots, "protocols/peer_to_peer/quic", CREATED_PROTOCOL)
    same_root = create("quic", ["environment"])
    (second / "quic.py").unlink()
    plugin_root = roots["home"] / ".panther" / "plugins"
    own = write_plugin(plugin_root, "services/testers/quic")

    next_root = create("quic", ["environment"])

    assert (same_root.exit_code, next_root.exit_code) == (2, 2), next_root.output
    assert f"is taken by the peer_to_peer plugin at {second}: " in same_root.output
    assert f"is taken by the tester plugin at {own}: " in next_root.output


@pytest.mark.parametrize("name,args,taken_by,existing", TAKEN_NAMES)
def test_an_output_dir_takes_the_name_of_a_plugin_of_another_kind(
    roots, tmp_path, name, args, taken_by, existing
):
    ship(roots, existing)
    out = tmp_path / "out"

    result = create(name, [*args, "--output-dir", str(out)], "--dev-mode")

    assert result.exit_code == 0, result.output
    assert (out / name / f"{name}.py").is_file()


def test_force_writes_an_environments_own_folder_beside_a_service_of_its_name(roots):
    ship(roots, "services/iut/quic/probe")
    own = ship(roots, "environments/network_environment/probe")

    result = create("probe", ["environment", "--force"], "--dev-mode")

    assert result.exit_code == 0, result.output
    assert "PluginType.NETWORK_ENVIRONMENT" in (own / "probe.py").read_text()


@pytest.mark.parametrize(
    "existing", ["environments/mixins/probe", "protocols/_old/probe"]
)
def test_a_plugin_in_a_kind_folder_discovery_skips_takes_no_name(roots, existing):
    ship(roots, existing, CREATED_PROTOCOL)

    result = create("probe", ["service", "--kind", "tester"], "--dev-mode")

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("kind", range(len(KINDS)))
def test_a_plugin_for_the_checkout_needs_no_home_folder(roots, monkeypatch, kind):
    """An installed PANTHER with no home folder has no plugins of the user there."""

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    name, args, folder = KINDS[kind]

    result = create(name, args, "--dev-mode")

    written = roots["checkout"] / "panther" / "plugins" / folder / name
    assert result.exit_code == 0, result.output
    assert (written / f"{name}.py").is_file()


@pytest.mark.parametrize(
    "root,mode",
    [
        ("checkout/panther/plugins", "--dev-mode"),
        ("checkout/panther/plugins", "--production-mode"),
        ("home/.panther/plugins", "--production-mode"),
    ],
)
@pytest.mark.parametrize("below", ["_hidden", "tests/deeper"])
def test_an_output_dir_in_a_folder_discovery_skips_gives_a_warning(
    roots, tmp_path, root, mode, below
):
    """The plugin is created, and the warning names the option and the folder."""
    iut = tmp_path / root / "services" / "iut"
    out = iut / below

    result = create(
        "probe", ["service", "--protocol", "quic", "--output-dir", str(out)], mode
    )

    skipped = iut.resolve() / Path(below).parts[0]
    assert result.exit_code == 0, result.output
    assert f"--output-dir {out} lies in {skipped}: " in result.output
    assert f"skips a folder named {skipped.name!r}" in result.output
    assert NEVER_REGISTERED in result.output
    assert (out / "probe" / "probe.py").is_file()


def test_a_relative_output_dir_in_a_skipped_folder_gives_a_warning(roots, monkeypatch):
    plugin_root = roots["checkout"] / "panther" / "plugins"
    plugin_root.mkdir(parents=True)
    monkeypatch.chdir(plugin_root)
    out = "services/iut/_hidden"

    result = create(
        "probe",
        ["service", "--protocol", "quic", "--output-dir", out],
        "--dev-mode",
    )

    assert result.exit_code == 0, result.output
    assert f"--output-dir {out} lies in {plugin_root / out}: " in result.output
    assert (plugin_root / out / "probe" / "probe.py").is_file()


def test_an_output_dir_that_opens_a_skipped_folder_in_another_case_gives_a_warning(
    roots, monkeypatch
):
    """The warning names the folder as discovery lists it.

    ``samefile`` answers as a disk that ignores case does, on any disk.
    """
    monkeypatch.setattr(Path, "samefile", lambda a, b: str(a).lower() == str(b).lower())
    iut = roots["checkout"] / "panther" / "plugins" / "services" / "iut"
    (iut / "tests").mkdir(parents=True)

    result = create(
        "probe",
        ["service", "--protocol", "quic", "--output-dir", str(iut / "Tests")],
        "--dev-mode",
    )

    assert result.exit_code == 0, result.output
    assert f"lies in {iut / 'tests'}: " in result.output
    assert "skips a folder named 'tests'" in result.output


@pytest.mark.parametrize("linked", ["root", "output"])
def test_an_output_dir_is_found_in_a_plugin_root_reached_through_a_link(
    roots, tmp_path, monkeypatch, linked
):
    """The link is in the plugin root's own path, or in the output folder's."""
    alias = tmp_path / "alias"
    alias.symlink_to(roots["home"], target_is_directory=True)
    given = roots["home"]
    if linked == "root":
        monkeypatch.setenv("HOME", str(alias))
    else:
        given = alias
    below = Path(".panther/plugins/services/iut/_hidden")

    result = create(
        "probe",
        ["service", "--protocol", "quic", "--output-dir", str(given / below)],
        "--production-mode",
    )

    assert result.exit_code == 0, result.output
    assert f"lies in {(roots['home'] / below).resolve()}: " in result.output
    assert (roots["home"] / below / "probe" / "probe.py").is_file()


def test_an_environments_output_dir_in_a_skipped_folder_gives_a_warning(roots):
    kind_folder = roots["checkout"] / "panther" / "plugins" / KINDS[2][2]
    out = kind_folder / "_hidden"

    result = create("probe", [*KINDS[2][1], "--output-dir", str(out)], "--dev-mode")

    assert result.exit_code == 0, result.output
    assert f"--output-dir {out} lies in {out}: " in result.output
    assert (out / "probe" / "probe.py").is_file()


@pytest.mark.parametrize("relative", [False, True])
@pytest.mark.parametrize(
    "link,target,warned",
    [("link", "tests", False), ("_link", "quic", True)],
)
def test_the_warning_reads_the_name_of_a_link_and_not_its_targets(
    roots, monkeypatch, link, target, warned, relative
):
    """Discovery reads the names a folder lists, and a link is listed by its own."""
    iut = roots["checkout"] / "panther" / "plugins" / "services" / "iut"
    (iut / target).mkdir(parents=True)
    (iut / link).symlink_to(iut / target, target_is_directory=True)
    monkeypatch.chdir(iut)
    out = link if relative else str(iut / link)

    result = create(
        "probe",
        ["service", "--protocol", "quic", "--output-dir", out],
        "--dev-mode",
    )

    assert result.exit_code == 0, result.output
    assert (NEVER_REGISTERED in result.output) is warned
    assert (f"lies in {iut / link}: " in result.output) is warned
    assert (iut / target / "probe" / "probe.py").is_file()


@pytest.mark.parametrize(
    "target,below,skipped",
    [
        ("elsewhere/inner", "_mine", None),
        ("checkout/panther/plugins/services/iut/_old/inner", "sub", "_old"),
    ],
)
def test_the_warning_goes_up_from_a_links_target_as_the_disk_does(
    roots, tmp_path, target, below, skipped
):
    """``link/..`` is the folder above the link's target, not the link's own."""
    iut = roots["checkout"] / "panther" / "plugins" / "services" / "iut"
    iut.mkdir(parents=True)
    (tmp_path / target).mkdir(parents=True)
    (iut / "link").symlink_to(tmp_path / target, target_is_directory=True)
    out = f"{iut}/link/../{below}"

    result = create(
        "probe",
        ["service", "--protocol", "quic", "--output-dir", out],
        "--dev-mode",
    )

    written = (tmp_path / target).parent / below / "probe" / "probe.py"
    assert result.exit_code == 0, result.output
    assert written.is_file()
    assert (NEVER_REGISTERED in result.output) is bool(skipped)
    if skipped:
        assert f"lies in {iut / skipped}: " in result.output


def test_an_output_dir_needs_no_home_folder(roots, monkeypatch):
    """An installed PANTHER still warns there about the shipped plugins' folders."""

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    out = roots["checkout"] / "panther/plugins/services/iut/_hidden"

    result = create(
        "probe", ["service", "--protocol", "quic", "--output-dir", str(out)]
    )

    assert result.exit_code == 0, result.output
    assert f"--output-dir {out} lies in {out}: " in result.output
    assert (out / "probe" / "probe.py").is_file()


@pytest.mark.parametrize(
    "out",
    [
        "checkout/panther/plugins/services/iut/quic",
        "home/.panther/plugins/services/iut/quic",
        "elsewhere/tests/_mine",
    ],
)
def test_an_output_dir_discovery_reads_or_never_scans_gives_no_warning(
    roots, tmp_path, out
):
    """The dot of ``~/.panther`` hides nothing, nor does a folder outside the roots."""
    result = create(
        "probe",
        ["service", "--protocol", "quic", "--output-dir", str(tmp_path / out)],
        "--production-mode",
    )

    assert result.exit_code == 0, result.output
    assert NEVER_REGISTERED not in result.output
    assert (tmp_path / out / "probe" / "probe.py").is_file()

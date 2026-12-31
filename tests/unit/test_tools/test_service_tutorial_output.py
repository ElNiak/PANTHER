"""The service tutorial writes the plugin that ``panther create plugin`` writes.

The tutorial hands the plugin to the plugin creator, so the plugin's folder
holds the creator's base file, which imports and registers under the plugin's
name and kind, and the tutorial's run reports whether the plugin was created.
A name that is not a Python identifier, which would give a base file that
does not compile, is refused before anything is written, and so is a name,
or an IUT's protocol, that plugin discovery skips as a folder name, which
would give a plugin that is never registered, and the name another plugin has,
of any kind. The example test config it writes loads as PANTHER reads it, and
the README's file table names it once it is written.
"""

import argparse
import importlib.util
import inspect
import runpy
import shlex
import sys

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.plugins.core.plugin_decorators import (
    get_decorated_plugins,
    restore_decorated_plugins,
)
from panther.tools.plugins import plugin_creator
from panther.tools.plugins.services.tutorials.tutorial import ServicePluginTutorial

#: Plugin names that are not Python identifiers.
BAD_NAMES = ("my-svc", "2fast")

#: Folder names plugin discovery never looks inside: a leading underscore, and
#: a folder of shared code.
SKIPPED_NAMES = ("_probe", "tests")

#: The refusal's reason for a name discovery skips.
NEVER_REGISTERED = "would never be registered"

#: The README's file-table row for the example test config.
TEST_CONFIG_ROW = "| `test_config.yaml` |"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Point HOME at a scratch directory while the config loader runs."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture
def registry():
    """Put the plugin registry back as it was once the case ends."""
    snapshot = get_decorated_plugins()
    yield
    restore_decorated_plugins(snapshot)


def import_base_file(path):
    """Import a generated plugin's base file, as plugin discovery does.

    Args:
        path: The plugin's ``<name>.py``.
    """
    spec = importlib.util.spec_from_file_location(f"tutorial_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


def answer_with(monkeypatch, answers):
    """Answer the tutorial's prompts, in order, with ``answers``.

    Args:
        monkeypatch: The case's monkeypatch fixture.
        answers: The replies, one per prompt.
    """
    replies = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(replies))


def folder_contents(folder):
    """Return each file under ``folder`` with its bytes.

    Args:
        folder: The folder to read.

    Returns:
        A dict from each file's path, relative to ``folder``, to its bytes.
    """
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def test_create_option_writes_an_importable_registered_plugin(tmp_path, registry):
    """``--create NAME --kind iut --protocol P`` exits 0 with a registered IUT."""
    tutorial = ServicePluginTutorial(output_dir=tmp_path)

    status = tutorial.run(
        argparse.Namespace(create="probe", kind="iut", protocol="quic")
    )

    assert status == 0
    base_file = tmp_path / "probe" / "probe.py"
    assert "get_service_name" not in base_file.read_text()
    assert not (tmp_path / "probe" / "test_config.yaml").exists()
    assert TEST_CONFIG_ROW not in (tmp_path / "probe" / "README.md").read_text()
    assert "iut:probe" not in get_decorated_plugins()
    import_base_file(base_file)
    assert "iut:probe" in get_decorated_plugins()


def test_a_second_create_is_refused(tmp_path):
    """A second ``--create`` of the same name exits 1 and changes no file."""
    tutorial = ServicePluginTutorial(output_dir=tmp_path)
    create = argparse.Namespace(create="probe", kind="tester", protocol=None)
    assert tutorial.run(create) == 0
    written = folder_contents(tmp_path)

    assert tutorial.run(create) == 1

    assert folder_contents(tmp_path) == written


def test_a_bare_create_without_a_protocol_is_refused(tmp_path, monkeypatch, capsys):
    """``--create NAME`` alone makes an IUT, which needs a protocol: it exits 1.

    The plugin root is moved under ``tmp_path``, so a write would land there.
    """
    monkeypatch.setattr(
        plugin_creator, "get_plugin_root", lambda in_development_mode=None: tmp_path
    )

    status = ServicePluginTutorial().run(argparse.Namespace(create="probe"))

    assert status == 1
    assert "An iut plugin needs a protocol" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_the_interactive_run_writes_a_registered_iut(
    tmp_path, registry, monkeypatch, capsys
):
    """Choosing an IUT, a name and a protocol writes the IUT and its extras.

    The Dockerfile is one of them, so the output does not say one is needed.
    """
    answer_with(monkeypatch, ["1", "probe", "quic"])

    assert ServicePluginTutorial(output_dir=tmp_path).run() == 0

    assert "needs a Dockerfile" not in capsys.readouterr().out
    folder = tmp_path / "probe"
    assert sorted(folder_contents(folder)) == [
        "Dockerfile",
        "README.md",
        "__init__.py",
        "probe.py",
        "test_config.yaml",
    ]
    readme = (folder / "README.md").read_text()
    assert str(folder) in readme
    assert TEST_CONFIG_ROW in readme
    assert "with one test that names the plugin |" in readme
    assert (
        "| `probe.py` | The plugin class, registered as `iut:probe`; each method "
        "you have to write raises an error that names it |\n"
    ) in readme
    [test] = yaml.safe_load((folder / "test_config.yaml").read_text())["tests"]
    assert test["services"] == {
        "probe_server": {
            "implementation": {"name": "probe", "type": "iut"},
            "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        },
        "aioquic_client": {
            "implementation": {"name": "aioquic", "type": "iut"},
            "protocol": {
                "name": "quic",
                "version": "rfc9000",
                "role": "client",
                "target": "probe_server",
            },
        },
    }
    import_base_file(folder / "probe.py")
    assert "iut:probe" in get_decorated_plugins()


@pytest.mark.parametrize(
    "protocol",
    [
        'a"b',
        "a\\b",
        "a\\q",
        "a\u2028b",
        "a\u2029b",
        "a\u0085b",
        "a\U0001f600b",
        None,
    ],
)
def test_the_readme_sample_reads_back_the_protocol_as_typed(tmp_path, protocol):
    """What YAML would read otherwise is escaped, in the client to add as well.

    That is a quote, a backslash and the line ends that only YAML knows, which
    would also end the comment that holds the client. Without a protocol, which
    an output folder allows, both hold a placeholder.
    """
    create = argparse.Namespace(create="probe", kind="iut", protocol=protocol)

    assert ServicePluginTutorial(output_dir=tmp_path).run(create) == 0

    readme = (tmp_path / "probe" / "README.md").read_text()
    sample = readme.split("```yaml\n")[1].split("```")[0]
    assert "None" not in sample
    [as_written] = yaml.safe_load(sample)["tests"]
    assert list(as_written["services"]) == ["probe_server"]
    head, client = sample.split("      # my_client:\n")
    client = client.replace("      # ", "      ")
    [test] = yaml.safe_load(f"{head}      my_client:\n{client}")["tests"]
    assert {
        service: entry["protocol"]["name"]
        for service, entry in test["services"].items()
    } == dict.fromkeys(["probe_server", "my_client"], protocol or "my_protocol")


def test_the_interactive_run_writes_a_registered_tester(
    tmp_path, registry, monkeypatch
):
    """Choosing a tester asks no protocol and registers the tester."""
    answer_with(monkeypatch, ["2", "probe"])

    assert ServicePluginTutorial(output_dir=tmp_path).run() == 0

    folder = tmp_path / "probe"
    [test] = yaml.safe_load((folder / "test_config.yaml").read_text())["tests"]
    assert test["services"]["probe_tester"]["implementation"] == {
        "name": "probe",
        "type": "testers",
    }
    import_base_file(folder / "probe.py")
    assert "tester:probe" in get_decorated_plugins()


def test_without_a_base_file_the_readme_says_it_is_to_be_written(tmp_path, monkeypatch):
    """Without Jinja2 the creator writes no ``<name>.py``, so no method raises."""
    monkeypatch.setattr(plugin_creator, "JINJA_AVAILABLE", False)
    create = argparse.Namespace(create="probe", kind="tester", protocol=None)

    assert ServicePluginTutorial(output_dir=tmp_path).run(create) == 0

    folder = tmp_path / "probe"
    assert not (folder / "probe.py").exists()
    readme = (folder / "README.md").read_text()
    assert (
        "| `probe.py` | To be written: the plugin class, registered as "
        "`tester:probe` |\n"
    ) in readme
    assert "raises an error" not in readme


@pytest.mark.parametrize("name", BAD_NAMES)
def test_the_creator_refuses_a_name_that_is_not_an_identifier(tmp_path, capsys, name):
    """``create_plugin`` writes nothing for a name that is not an identifier."""
    created = plugin_creator.create_plugin(
        "service", name, kind="tester", output_dir=tmp_path
    )

    assert created is False
    assert "not a Python identifier" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", BAD_NAMES)
def test_create_refuses_a_name_that_is_not_an_identifier(tmp_path, capsys, name):
    """``--create`` with a name that is not an identifier exits 1, writing nothing."""
    tutorial = ServicePluginTutorial(output_dir=tmp_path)

    status = tutorial.run(argparse.Namespace(create=name, kind="iut", protocol="quic"))

    assert status == 1
    assert "not a Python identifier" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", BAD_NAMES)
def test_the_create_script_exits_1_for_a_name_that_is_not_an_identifier(
    tmp_path, monkeypatch, name
):
    """The script's ``--create`` exits 1 and writes nothing under the plugin root."""
    monkeypatch.setattr(
        plugin_creator, "get_plugin_root", lambda in_development_mode=None: tmp_path
    )
    script = inspect.getfile(ServicePluginTutorial)
    monkeypatch.setattr(
        sys, "argv", [script, "--create", name, "--kind", "iut", "--protocol", "quic"]
    )

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(script, run_name="__main__")

    assert exit_info.value.code == 1
    assert list(tmp_path.iterdir()) == []


def test_the_interactive_run_asks_again_for_a_name_that_is_not_an_identifier(
    tmp_path, monkeypatch, capsys
):
    """A name with a leading digit is asked again; the next name is created."""
    answer_with(monkeypatch, ["2", "2fast", "probe"])

    assert ServicePluginTutorial(output_dir=tmp_path).run() == 0

    assert "lowercase Python identifier" in capsys.readouterr().out
    assert sorted(path.name for path in tmp_path.iterdir()) == ["probe"]


def test_the_interactive_run_asks_again_for_a_name_whose_class_python_renames(
    tmp_path, monkeypatch, capsys
):
    """The creator would refuse it after the last question, so the prompt does."""
    answer_with(monkeypatch, ["1", "\u00aab_iu", "probe", "quic"])

    assert ServicePluginTutorial(output_dir=tmp_path).run() == 0

    assert "so PANTHER would not find it" in capsys.readouterr().out
    assert sorted(path.name for path in tmp_path.iterdir()) == ["probe"]


@pytest.mark.parametrize("name", SKIPPED_NAMES)
def test_the_creator_refuses_a_name_discovery_skips(tmp_path, capsys, name):
    """``create_plugin`` writes nothing for a plugin discovery would never find."""
    created = plugin_creator.create_plugin(
        "service", name, kind="tester", output_dir=tmp_path
    )

    assert created is False
    assert NEVER_REGISTERED in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", SKIPPED_NAMES)
def test_create_refuses_a_name_discovery_skips(tmp_path, capsys, name):
    """``--create`` with a name discovery skips exits 1, writing nothing."""
    tutorial = ServicePluginTutorial(output_dir=tmp_path)

    status = tutorial.run(argparse.Namespace(create=name, kind="iut", protocol="quic"))

    assert status == 1
    assert NEVER_REGISTERED in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("protocol", SKIPPED_NAMES)
def test_create_refuses_a_protocol_discovery_skips(
    tmp_path, monkeypatch, capsys, protocol
):
    """``--create`` with a protocol whose folder discovery skips exits 1.

    With no output folder the protocol names a folder; the plugin root is
    moved under ``tmp_path``, where nothing is written.
    """
    monkeypatch.setattr(
        plugin_creator, "get_plugin_root", lambda in_development_mode=None: tmp_path
    )

    status = ServicePluginTutorial().run(
        argparse.Namespace(create="probe", kind="iut", protocol=protocol)
    )

    out = capsys.readouterr().out
    assert status == 1
    assert "Invalid protocol name: " in out
    assert f"skips a folder named {protocol!r}" in out
    assert "Tutorial error" not in out
    assert list(tmp_path.iterdir()) == []


def test_create_refuses_the_name_of_another_iut(tmp_path, monkeypatch, capsys):
    """``--create`` with the name of an IUT of another protocol exits 1.

    The checkout's plugin root is moved under ``tmp_path``.
    """
    monkeypatch.setattr(plugin_creator, "CHECKOUT_PLUGIN_ROOT", tmp_path)
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: True)
    first = tmp_path / "services" / "iut" / "quic" / "probe"
    first.mkdir(parents=True)
    (first / "probe.py").write_text("# first\n")
    before = folder_contents(tmp_path)

    status = ServicePluginTutorial().run(
        argparse.Namespace(create="probe", kind="iut", protocol="minip")
    )

    out = capsys.readouterr().out
    assert status == 1
    assert f"'probe' is taken by the iut plugin at {first}" in out
    assert "Tutorial error" not in out
    assert folder_contents(tmp_path) == before
    assert [path.name for path in first.parents[1].iterdir()] == ["quic"]


def test_create_refuses_the_name_of_an_environment(tmp_path, monkeypatch, capsys):
    """``--create`` with the name of a plugin that is no service exits 1.

    The checkout's plugin root is moved under ``tmp_path``.
    """
    monkeypatch.setattr(plugin_creator, "CHECKOUT_PLUGIN_ROOT", tmp_path)
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: True)
    taken = tmp_path / "environments" / "execution_environment" / "probe"
    taken.mkdir(parents=True)
    (taken / "probe.py").write_text("# first\n")

    status = ServicePluginTutorial().run(
        argparse.Namespace(create="probe", kind="tester", protocol=None)
    )

    out = capsys.readouterr().out
    assert status == 1
    assert f"'probe' is taken by the execution_environment plugin at {taken}" in out
    assert "Tutorial error" not in out
    assert not (tmp_path / "services").exists()


def test_the_interactive_run_asks_again_for_a_name_discovery_skips(
    tmp_path, monkeypatch, capsys
):
    """Each name discovery skips is asked again; a name with an underscore is not."""
    answer_with(monkeypatch, ["2", *SKIPPED_NAMES, "my_svc"])

    assert ServicePluginTutorial(output_dir=tmp_path).run() == 0

    assert capsys.readouterr().out.count(NEVER_REGISTERED) == len(SKIPPED_NAMES)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["my_svc"]


def test_the_interactive_run_asks_again_for_a_protocol_discovery_skips(
    tmp_path, monkeypatch, capsys
):
    """An IUT's protocol names the folder that holds it, so the same rule applies.

    With no output folder, the IUT goes under ``services/iut/<protocol>``; the
    plugin root is moved under ``tmp_path``.
    """
    monkeypatch.setattr(
        plugin_creator, "get_plugin_root", lambda in_development_mode=None: tmp_path
    )
    answer_with(monkeypatch, ["1", "probe", *SKIPPED_NAMES, "quic"])

    assert ServicePluginTutorial().run() == 0

    assert capsys.readouterr().out.count(NEVER_REGISTERED) == len(SKIPPED_NAMES)
    iut_folder = tmp_path / "services" / "iut"
    assert sorted(path.name for path in iut_folder.iterdir()) == ["quic"]
    assert (iut_folder / "quic" / "probe" / "probe.py").is_file()


def test_a_tester_run_after_an_iut_run_creates_the_tester(tmp_path, monkeypatch):
    """One tutorial runs an IUT, then a tester: the tester takes no protocol."""
    tutorial = ServicePluginTutorial(output_dir=tmp_path)
    iut = argparse.Namespace(create="one", kind="iut", protocol="quic")
    assert tutorial.run(iut) == 0
    answer_with(monkeypatch, ["2", "two"])

    assert tutorial.run() == 0

    assert (tmp_path / "two" / "two.py").is_file()


def test_an_interactive_run_into_a_refused_creation_exits_1(
    tmp_path, monkeypatch, capsys
):
    """A refused creation ends the interactive run with 1, before the next step.

    The run must stop on the refusal itself, not on an error a later step
    raises, so the output holds no tutorial error and no test configuration.
    """
    (tmp_path / "probe").mkdir()
    answer_with(monkeypatch, ["1", "probe", "quic"])

    assert ServicePluginTutorial(output_dir=tmp_path).run() == 1

    out = capsys.readouterr().out
    assert "Plugin already exists" in out
    assert "Tutorial error" not in out
    assert "Created test configuration" not in out
    assert list(tmp_path.rglob("*")) == [tmp_path / "probe"]


def test_the_next_steps_quote_the_plugin_folder(tmp_path, monkeypatch, capsys):
    """The printed ``cd`` line quotes a folder whose path holds a space."""
    output_dir = tmp_path / "with space"
    answer_with(monkeypatch, ["2", "probe"])

    assert ServicePluginTutorial(output_dir=output_dir).run() == 0

    quoted = shlex.quote(str(output_dir / "probe"))
    assert quoted.startswith("'")
    assert f"cd {quoted}\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("answers", "services"),
    (
        (["1", "probe", "quic"], ["aioquic_client", "probe_server"]),
        (["2", "probe"], ["probe_tester", "quic_server"]),
    ),
)
def test_the_example_test_config_loads(tmp_path, monkeypatch, answers, services):
    """The test config the tutorial writes loads with nothing left over.

    The plugin's base file is not imported here: the load registers the
    shipped plugins, which must stay registered for the cases that follow.
    """
    answer_with(monkeypatch, answers)
    assert ServicePluginTutorial(output_dir=tmp_path / "plugins").run() == 0

    _, experiment = ConfigurationManager().load_full_config(
        str(tmp_path / "plugins" / "probe" / "test_config.yaml")
    )

    [test] = experiment.tests
    assert not experiment.model_extra, sorted(experiment.model_extra)
    assert not test.model_extra, sorted(test.model_extra)
    assert sorted(test.services) == services

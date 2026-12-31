"""The environment tutorial writes the plugin that ``panther create plugin`` writes.

``--create`` and the network and execution menus hand the plugin to the plugin
creator: its folder holds the rendered base file, which imports and registers
under the plugin's name and kind, with no raw template and no byte-code, even
under a path with a space. A name that is not a Python identifier, which
would give a base file that does not compile, is refused before anything is
written, and so is a name plugin discovery skips as a folder name, or one
another plugin has. The README describes only the files the creator wrote and
the class it wrote, credits the tutorial with itself, says the class
registers with nothing to install only in a folder discovery scans, and asks for
the creator's class when no rendered class can be read. Its experiment config
loads as PANTHER reads it, and the README and the next steps name commands
PANTHER has and files the folder holds, with the plugin's folder quoted for a
shell.
"""

import ast
import importlib.util
import inspect
import runpy
import shlex
import sys

import pytest
import yaml

from panther.cli.commands.plugins import plugins
from panther.config import ConfigurationManager
from panther.plugins.core.plugin_decorators import (
    get_decorated_plugins,
    restore_decorated_plugins,
)
from panther.tools.plugins import plugin_creator
from panther.tools.plugins.environments.tutorials.tutorial import (
    EnvironmentPluginTutorial,
)

README_YAML_START = "```yaml\n# experiment.yaml\n"

#: Plugin names that are not Python identifiers.
BAD_NAMES = ("my-env", "2fast")

#: Folder names plugin discovery never looks inside: a leading underscore, and
#: a folder of shared code.
SKIPPED_NAMES = ("_probe", "tests")

#: README text that describes files, commands or abilities the plugin
#: creator's output does not have: an install copy, a requirements file, a
#: Dockerfile, a tests folder, a command PANTHER's CLI does not define, the
#: containers, networks, tools and methods of a class it did not write, a
#: call of the class as one that takes no arguments, and settings of a config
#: file nothing writes.
ABSENT_FROM_README = (
    "$PANTHER_HOME",
    "requirements.txt",
    "docker build",
    "python -m pytest",
    "list-plugins",
    "NetworkEnvironment",
    "ExecutionEnvironment",
    "specialized execution capabilities",
    "Service Deployment**",
    "Docker Engine",
    "Network administration privileges",
    "docker version",
    "docker logs",
    "which <tool>",
    "setup_custom_routing",
    "custom_analysis",
    "Environment()",
    "env.setup(",
    "`README.md`: this file",
    "debug_mode: true",
)

#: The README's line for a plugin in a folder discovery scans.
NOTHING_TO_INSTALL = "nothing to install or build"

#: What the README's configuration says of a class the creator wrote.
CREATOR_WROTE_THEM = "name, kind and class, as the plugin creator wrote them\n"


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


def readme_config_text(folder):
    """Return the experiment config in a plugin's README.

    Args:
        folder: The plugin's folder.

    Returns:
        The text of the README's experiment config.
    """
    readme = (folder / "README.md").read_text()
    assert "validate-plugin" not in readme
    return readme.split(README_YAML_START, 1)[1].split("```", 1)[0]


def readme_experiment(folder):
    """Return the one test of the experiment config in a plugin's README.

    Args:
        folder: The plugin's folder.

    Returns:
        The config's only test, as a dict.
    """
    config = yaml.safe_load(readme_config_text(folder))
    assert sorted(config) == ["tests"], config
    [test] = config["tests"]
    return test


def test_create_writes_a_rendered_plugin_without_bytecode(tmp_path, registry):
    """``--create NAME`` under a path with a space writes the rendered base file."""
    output_dir = tmp_path / "with space"

    assert EnvironmentPluginTutorial(output_dir=output_dir).create_new_plugin("probe")

    folder = output_dir / "probe"
    assert sorted(folder_contents(folder)) == ["__init__.py", "probe.py"]
    assert "network_environment:probe" not in get_decorated_plugins()
    import_base_file(folder / "probe.py")
    assert "network_environment:probe" in get_decorated_plugins()


def test_create_takes_the_execution_kind(tmp_path, registry):
    """``--create NAME --kind execution_environment`` registers that kind."""
    tutorial = EnvironmentPluginTutorial(output_dir=tmp_path)

    assert tutorial.create_new_plugin("probe", kind="execution_environment")

    import_base_file(tmp_path / "probe" / "probe.py")
    assert "execution_environment:probe" in get_decorated_plugins()


def test_create_refuses_an_existing_plugin(tmp_path):
    """A second ``--create`` of the same name returns False and changes no file."""
    tutorial = EnvironmentPluginTutorial(output_dir=tmp_path)
    assert tutorial.create_new_plugin("probe")
    written = folder_contents(tmp_path)

    assert not tutorial.create_new_plugin("probe")

    assert folder_contents(tmp_path) == written


def test_the_network_menu_writes_a_registered_plugin(tmp_path, registry, monkeypatch):
    """Menu 1 writes the base file and a README whose config names the plugin."""
    answer_with(monkeypatch, ["probe", ""])

    EnvironmentPluginTutorial(output_dir=tmp_path).network_environment_tutorial()

    folder = tmp_path / "probe"
    assert sorted(folder_contents(folder)) == ["README.md", "__init__.py", "probe.py"]
    test = readme_experiment(folder)
    assert test["network_environment"] == {"type": "probe"}
    assert "execution_environment" not in test
    assert isinstance(test["services"], dict) and test["services"]
    import_base_file(folder / "probe.py")
    assert "network_environment:probe" in get_decorated_plugins()


def test_the_execution_menu_writes_a_registered_plugin(tmp_path, registry, monkeypatch):
    """Menu 2 writes the base file and a README whose config lists the plugin."""
    answer_with(monkeypatch, ["probe", ""])

    EnvironmentPluginTutorial(output_dir=tmp_path).execution_environment_tutorial()

    folder = tmp_path / "probe"
    assert sorted(folder_contents(folder)) == ["README.md", "__init__.py", "probe.py"]
    test = readme_experiment(folder)
    assert test["network_environment"] == {"type": "docker_compose"}
    assert test["execution_environment"] == [{"type": "probe"}]
    assert isinstance(test["services"], dict) and test["services"]
    import_base_file(folder / "probe.py")
    assert "execution_environment:probe" in get_decorated_plugins()


@pytest.mark.parametrize(
    "menu", ("network_environment_tutorial", "execution_environment_tutorial")
)
def test_the_readme_config_loads(tmp_path, monkeypatch, menu):
    """The README's experiment config loads with nothing left over.

    The plugin's base file is not imported here: the load registers the
    shipped plugins, which must stay registered for the cases that follow.
    """
    answer_with(monkeypatch, ["probe", ""])
    getattr(EnvironmentPluginTutorial(output_dir=tmp_path / "plugins"), menu)()
    path = tmp_path / "experiment.yaml"
    path.write_text(readme_config_text(tmp_path / "plugins" / "probe"))

    _, experiment = ConfigurationManager().load_full_config(str(path))

    [test] = experiment.tests
    assert not experiment.model_extra, sorted(experiment.model_extra)
    assert not test.model_extra, sorted(test.model_extra)
    assert sorted(test.services) == ["quic_client", "quic_server"]


@pytest.mark.parametrize(
    ("menu", "kind", "called", "prepared", "released"),
    (
        (
            "network_environment_tutorial",
            "network_environment",
            " and calls its `initialize`, `setup_environment`, `run` and\n"
            "`teardown_environment` methods, in that order.\n",
            "Prepare the environment before setup_environment is called.\n",
            "Release what this environment set up.\n",
        ),
        (
            "execution_environment_tutorial",
            "execution_environment",
            ", and the test's network environment calls its\n"
            "`setup_environment` method when it applies execution environments, as\n"
            "`docker_compose` does. The test calls its `teardown_environment` method "
            "at its\nend: PANTHER's default does nothing, so override it to release "
            "what\n`setup_environment` set up.\n",
            "Prepare the environment, for PANTHER's interface: no run calls this "
            "method.\n",
            "Release resources, for PANTHER's interface: no run calls this method.\n",
        ),
    ),
    ids=("network", "execution"),
)
def test_the_readme_describes_the_files_the_creator_wrote(
    tmp_path, monkeypatch, menu, kind, called, prepared, released
):
    """The README names the class the base file defines and quotes its folder.

    It lists every method but the constructor, says which are called and that
    ``handle_event`` does nothing, asks for the ones that raise, credits the
    tutorial with the README, and, for an output folder discovery does not
    scan, says so instead of saying there is nothing to install.
    """
    output_dir = tmp_path / "with space"
    answer_with(monkeypatch, ["probe", ""])

    getattr(EnvironmentPluginTutorial(output_dir=output_dir), menu)()

    folder = output_dir / "probe"
    readme = (folder / "README.md").read_text()
    [class_node] = [
        node
        for node in ast.parse((folder / "probe.py").read_text()).body
        if isinstance(node, ast.ClassDef)
    ]
    class_name = class_node.name
    assert f'plugin_class: "{class_name}"' in readme
    assert f"`{kind}:probe`" in readme
    methods = [
        node.name
        for node in class_node.body
        if isinstance(node, ast.FunctionDef) and node.name != "__init__"
    ]
    assert {"_do_deploy_services", "_do_teardown_environment"} <= set(methods)
    assert [method for method in methods if f"- `{method}`: " not in readme] == []
    assert "- `__init__`" not in readme
    assert f"- `probe.py`: the `{class_name}` class, registered as" in readme
    assert "- `handle_event`: Do nothing with an event sent" in readme
    assert f"- `initialize`: {prepared}" in readme
    assert f"- `_do_teardown_environment`: {released}" in readme
    assert f"builds\n`{class_name}`{called}" in readme
    assert f"write\nthe methods of `{class_name}` that raise" in readme
    assert "you have to write raises an\nerror that names it until you do." in readme
    assert "The environment plugin tutorial added `README.md`" in readme
    assert f"Plugin discovery does not scan `{output_dir}`" in readme
    assert NOTHING_TO_INSTALL not in readme
    quoted = shlex.quote(str(folder))
    assert quoted.startswith("'")
    assert f"panther plugins validate {quoted}\n" in readme
    assert f"ls {quoted}\n" in readme
    assert f"panther plugins list --type {kind}\n" in readme
    assert "list" in plugins.commands
    assert [text for text in ABSENT_FROM_README if text in readme] == []


def test_a_plugin_where_discovery_looks_needs_nothing_installed(tmp_path, monkeypatch):
    """With no output folder the README says the class registers as it is.

    The plugin lands in the kind folder discovery scans. The plugin root is
    moved under ``tmp_path``.
    """
    monkeypatch.setattr(plugin_creator, "CHECKOUT_PLUGIN_ROOT", tmp_path)
    monkeypatch.setattr(
        plugin_creator, "get_plugin_root", lambda in_development_mode=None: tmp_path
    )
    answer_with(monkeypatch, ["probe", ""])

    EnvironmentPluginTutorial().network_environment_tutorial()

    kind_folder = tmp_path / "environments" / "network_environment"
    readme = (kind_folder / "probe" / "README.md").read_text()
    assert f"Plugin discovery scans `{kind_folder}`" in readme
    assert NOTHING_TO_INSTALL in readme
    assert CREATOR_WROTE_THEM in readme
    assert "does not scan" not in readme


def test_where_discovery_looks_a_missing_class_is_still_to_register(
    tmp_path, monkeypatch
):
    """With no class to read the README says when PANTHER will register it.

    The plugin lands in the user's own plugin folder, under a temporary HOME,
    and without Jinja2 it has no ``<name>.py``.
    """
    monkeypatch.setattr(plugin_creator, "JINJA_AVAILABLE", False)
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    answer_with(monkeypatch, ["probe", ""])

    EnvironmentPluginTutorial().network_environment_tutorial()

    plugin_root = tmp_path / "home" / ".panther" / "plugins"
    kind_folder = plugin_root / "environments" / "network_environment"
    assert not (kind_folder / "probe" / "probe.py").exists()
    readme = (kind_folder / "probe" / "README.md").read_text()
    assert (
        f"Plugin discovery scans `{kind_folder}`: once\n"
        "`probe.py` holds the class, PANTHER registers it from there.\n"
    ) in readme
    assert "# The plugin's name, kind and class\n" in readme
    absent = (NOTHING_TO_INSTALL, CREATOR_WROTE_THEM, "PANTHER imports")
    assert [text for text in absent if text in readme] == []


@pytest.mark.parametrize(
    ("name", "class_name"),
    (
        ("probe", "ProbeEnvironment"),
        ("my_probe", "MyProbeEnvironment"),
        ("h3x", "H3xEnvironment"),
    ),
)
@pytest.mark.parametrize(
    ("jinja", "rendered"),
    (
        (False, None),
        (True, "VALUE = 1\n"),
    ),
    ids=("without-jinja", "no-class"),
)
def test_without_a_rendered_class_the_readme_names_the_creators_class(
    tmp_path, monkeypatch, jinja, rendered, name, class_name
):
    """A base file that is absent, or holds no class, still gives a README.

    Without Jinja2 the creator copies its template as it is and writes no
    ``<name>.py``; a template that renders no class leaves nothing to read. The
    README then says that the class the creator names has to be written, and
    speaks of no method it has.
    """
    monkeypatch.setattr(plugin_creator, "JINJA_AVAILABLE", jinja)

    def render_without_a_class(template_path, output_path, context):
        output_path.write_text(rendered)
        return True

    monkeypatch.setattr(plugin_creator, "render_jinja_template", render_without_a_class)
    answer_with(monkeypatch, [name, ""])

    EnvironmentPluginTutorial(output_dir=tmp_path).network_environment_tutorial()

    readme = (tmp_path / name / "README.md").read_text()
    assert f'plugin_class: "{class_name}"' in readme
    assert f"no `{class_name}` class yet: write it in\n`{name}.py`" in readme
    assert f"To extend the {name} network environment, write" in readme
    absent = (
        f"- `{name}.py`",
        "listed under Features",
        "raises an",
        "calls its",
        "has these methods",
    )
    assert [text for text in absent if text in readme] == []


@pytest.mark.parametrize("name", SKIPPED_NAMES)
def test_the_creator_refuses_a_name_discovery_skips(tmp_path, capsys, name):
    """``create_plugin`` writes no environment discovery would never find."""
    created = plugin_creator.create_plugin(
        "environment", name, kind="network_environment", output_dir=tmp_path
    )

    assert created is False
    assert "would never be registered" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_the_network_menu_writes_nothing_for_the_name_of_a_service(
    tmp_path, monkeypatch, capsys
):
    """Menu 1 with the name of an IUT writes nothing and says which plugin has it.

    The checkout's plugin root is moved under ``tmp_path``.
    """
    monkeypatch.setattr(plugin_creator, "CHECKOUT_PLUGIN_ROOT", tmp_path)
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: True)
    taken = tmp_path / "services" / "iut" / "quic" / "probe"
    taken.mkdir(parents=True)
    (taken / "probe.py").write_text("# first\n")
    answer_with(monkeypatch, ["probe", ""])

    EnvironmentPluginTutorial().network_environment_tutorial()

    out = capsys.readouterr().out
    assert f"'probe' is taken by the iut plugin at {taken}" in out
    assert not (tmp_path / "environments").exists()


@pytest.mark.parametrize("name", SKIPPED_NAMES)
def test_the_network_menu_writes_nothing_for_a_name_discovery_skips(
    tmp_path, monkeypatch, capsys, name
):
    """Menu 1 with a name discovery skips writes nothing and says why."""
    answer_with(monkeypatch, [name, ""])

    EnvironmentPluginTutorial(output_dir=tmp_path).network_environment_tutorial()

    assert "would never be registered" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_the_next_steps_of_create_name_no_readme(tmp_path, capsys):
    """``--create`` writes no README, so its next steps do not send you to one.

    The menus write one, and their next steps name it.
    """
    EnvironmentPluginTutorial(output_dir=tmp_path).create_new_plugin("probe")

    out = capsys.readouterr().out
    assert "Add usage examples" in out
    assert [
        text for text in ("README.md", "Document configuration options") if text in out
    ] == []


def test_the_next_steps_of_a_menu_name_its_readme(tmp_path, monkeypatch, capsys):
    """Menu 1 writes a README, and its next steps send you to it."""
    answer_with(monkeypatch, ["probe", ""])

    EnvironmentPluginTutorial(output_dir=tmp_path).network_environment_tutorial()

    out = capsys.readouterr().out
    assert "Review and update README.md" in out
    assert "Document configuration options" in out


@pytest.mark.parametrize("name", BAD_NAMES)
def test_the_creator_refuses_a_name_that_is_not_an_identifier(tmp_path, capsys, name):
    """``create_plugin`` writes no environment for a name that is not one."""
    created = plugin_creator.create_plugin(
        "environment", name, kind="network_environment", output_dir=tmp_path
    )

    assert created is False
    assert "not a Python identifier" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", BAD_NAMES)
def test_create_refuses_a_name_that_is_not_an_identifier(tmp_path, name):
    """``--create`` with a name that is not an identifier writes nothing."""
    tutorial = EnvironmentPluginTutorial(output_dir=tmp_path)

    assert not tutorial.create_new_plugin(name)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", BAD_NAMES)
def test_the_create_script_exits_1_for_a_name_that_is_not_an_identifier(
    tmp_path, monkeypatch, name
):
    """The script's ``--create`` exits 1 and writes nothing under the plugin root."""
    monkeypatch.setattr(
        plugin_creator, "get_plugin_root", lambda in_development_mode=None: tmp_path
    )
    script = inspect.getfile(EnvironmentPluginTutorial)
    monkeypatch.setattr(sys, "argv", [script, "--create", name])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(script, run_name="__main__")

    assert exit_info.value.code == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("options", "replies"),
    [
        ((), ("1", "probe", "")),
        ((), ("2", "probe", "")),
        ((), ("3",)),
        (("--create", "probe"), ()),
    ],
    ids=["network menu", "execution menu", "examples menu", "create"],
)
def test_an_error_while_writing_is_said_and_exits_1(
    tmp_path, monkeypatch, capsys, options, replies
):
    """An error of the file system ends the script with its text, not a traceback."""
    in_the_way = tmp_path / "file"
    in_the_way.write_text("mine\n")
    script = inspect.getfile(EnvironmentPluginTutorial)
    monkeypatch.setattr(
        sys, "argv", [script, "--output-dir", str(in_the_way), *options]
    )
    left = iter(replies)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(left))

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(script, run_name="__main__")

    assert exit_info.value.code == 1
    assert "Tutorial error: [Errno " in capsys.readouterr().out
    assert in_the_way.read_text() == "mine\n"


def test_the_network_menu_writes_nothing_for_a_name_that_is_not_an_identifier(
    tmp_path, monkeypatch, capsys
):
    """Menu 1 with a hyphenated name writes nothing and says why."""
    answer_with(monkeypatch, ["custom-docker", ""])

    EnvironmentPluginTutorial(output_dir=tmp_path).network_environment_tutorial()

    assert "not a Python identifier" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_the_next_steps_name_a_command_that_exists(tmp_path, capsys):
    """The next steps check the plugin with ``panther plugins validate``.

    They name only what the plugin creator wrote, and quote the plugin's
    folder, whose path here holds a space.
    """
    folder = tmp_path / "with space"
    EnvironmentPluginTutorial().show_next_steps(folder)

    out = capsys.readouterr().out
    quoted = shlex.quote(str(folder))
    assert quoted.startswith("'")
    assert "validate-plugin" not in out
    assert f"panther plugins validate {quoted}\n" in out
    assert f"cd {quoted}\n" in out
    assert "validate" in plugins.commands
    assert [
        text
        for text in ("python -m pytest", "configuration schema", "Dockerfile")
        if text in out
    ] == []

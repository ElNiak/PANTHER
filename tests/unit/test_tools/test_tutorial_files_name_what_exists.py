"""What the tutorials' READMEs and Dockerfile name exists.

The service and environment tutorials write a README, and the service one a
Dockerfile, beside the plugin. Each case writes a plugin of one kind, into a
folder of its own or into the folder plugin discovery scans, and reads the files
written there: a link is one of the project's addresses or a file beside the
README, a ``panther`` command line is one the CLI takes, a module to read can be
found, a file named is one the README has the reader write, a log named is one a
run writes, a method, a plugin type and an environment variable named are ones
PANTHER reads, a folder is called scanned when discovery looks into it, the folder
a plugin is to be moved into is the one discovery scans, the Dockerfile's
entrypoint and user are the ones the shipped services have, and the versions asked
for are pyproject.toml's.
"""

import importlib.util
import inspect
import re
import runpy
import shlex
import subprocess
import sys
from pathlib import Path

try:  # Python 3.11 and later
    import tomllib
except ModuleNotFoundError:  # Python 3.10, where pytest itself pins tomli
    import tomli as tomllib

import click
import pytest
from click.testing import CliRunner

import panther
import panther_builder
from panther.cli.core.main import cli
from panther.config.core.components.builders import GlobalConfigBuilder
from panther.config.core.models.global_config import GlobalConfig
from panther.core.experiment_manager import ExperimentManager
from panther.core.outputs.output_collector import IOutputCollector
from panther.tools.plugins import plugin_creator
from panther.tools.plugins.environments.tutorials.tutorial import (
    EnvironmentPluginTutorial,
)
from panther.tools.plugins.services.tutorials.tutorial import ServicePluginTutorial

#: The project's addresses, as pyproject.toml declares them.
PROJECT_ADDRESSES = (
    "https://elniak.github.io/PANTHER/",
    "https://github.com/ElNiak/PANTHER/issues",
)

SERVICE_KINDS = ("iut", "tester")

ENVIRONMENT_KINDS = ("network_environment", "execution_environment")

#: The folder of the plugin tree in which discovery looks for each service kind.
SERVICE_FOLDERS = {"iut": "services/iut/quic", "tester": "services/testers"}

#: The answers each kind's menu is given: a service's kind, the name, then a
#: protocol for an iut or a description for an environment.
ANSWERS = {
    "iut": ("1", "probe", "quic"),
    "tester": ("2", "probe"),
    "network_environment": ("probe", ""),
    "execution_environment": ("probe", ""),
}

#: A service Dockerfile that ships, whose entrypoint works.
SHIPPED_DOCKERFILE = (
    Path(inspect.getfile(panther)).parent
    / "plugins/services/iut/quic/aioquic/Dockerfile"
)


@pytest.fixture(params=["named folder", "plugin folder"])
def output_dir(request, tmp_path, monkeypatch):
    """Send the tutorial's files to a named folder or to the default one."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        plugin_creator,
        "get_plugin_root",
        lambda in_development_mode=None: tmp_path / "plugins",
    )
    return tmp_path / "with space" if request.param == "named folder" else None


@pytest.fixture(params=SERVICE_KINDS + ENVIRONMENT_KINDS)
def kind(request):
    """Name the plugin's kind; a test of some kinds only names them itself."""
    return request.param


@pytest.fixture
def plugin(kind, output_dir, tmp_path, monkeypatch):
    """Write a plugin of the kind through its menu, and return its folder."""
    replies = iter(ANSWERS[kind])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(replies))
    if kind in SERVICE_KINDS:
        assert ServicePluginTutorial(output_dir=output_dir).run() == 0
    else:
        tutorial = EnvironmentPluginTutorial(output_dir=output_dir)
        getattr(tutorial, f"{kind}_tutorial")()
    [readme] = tmp_path.rglob("README.md")
    return readme.parent


def code_blocks(readme, language):
    """Return the text of each code block of a language in a README.

    Args:
        readme: The README's text.
        language: The language the blocks name.

    Returns:
        The blocks' texts, in order, with the indentation of a list taken off.
    """
    blocks = re.findall(rf"^( *)```{language}\n(.*?)^ *```", readme, re.M | re.S)
    return [re.sub(rf"^{indent}", "", text, flags=re.M) for indent, text in blocks]


def panther_commands(readme):
    """Return each command line that runs ``panther``, its variables apart.

    Args:
        readme: The README's text.

    Returns:
        For each command, in order, the variables set before ``panther``, by
        name, and the list of words after it.
    """
    commands = []
    for line in "".join(code_blocks(readme, "bash")).splitlines():
        words = shlex.split(line, comments=True)
        variables = {}
        while words and re.match(r"\w+=", words[0]):
            name, _, value = words.pop(0).partition("=")
            variables[name] = value
        if words and words[0] == "panther":
            commands.append((variables, words[1:]))
    return commands


def inline_panther_commands(readme):
    """Return each ``panther`` command a README names in its running text.

    Args:
        readme: The README's text.

    Returns:
        For each command, in order, the list of words after ``panther``.
    """
    text = re.sub(r"^ *```.*?^ *```", "", readme, flags=re.M | re.S)
    return [shlex.split(span) for span in re.findall(r"`panther\s+([^`]+)`", text)]


def parse(words):
    """Parse a command line as the CLI does, without running the command.

    Args:
        words: The words after ``panther``.

    Raises:
        click.UsageError: If the CLI does not take them.
    """
    command = cli
    context = click.Context(cli, info_name="panther")
    while isinstance(command, click.Group):
        name, command, words = command.resolve_command(context, words)
        context = click.Context(command, info_name=name, parent=context)
    command.make_context(command.name, list(words), parent=context.parent)


def test_every_link_leads_somewhere(plugin):
    """A link is a project address, or a path that exists from the README."""
    links = re.findall(r"\]\(([^)]+)\)", (plugin / "README.md").read_text())

    assert links
    for link in links:
        assert link in PROJECT_ADDRESSES or (plugin / link).exists(), link


def test_every_panther_command_is_one_the_cli_takes(plugin, tmp_path, monkeypatch):
    """Each ``panther`` line parses, once the README's experiment is saved."""
    readme = (plugin / "README.md").read_text()
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    (workdir / "experiment.yaml").write_text(code_blocks(readme, "yaml")[-1])
    commands = [words for _, words in panther_commands(readme)]

    assert ["plugins", "validate", str(plugin)] in commands
    for words in commands:
        parse(words)


def test_each_command_named_in_the_text_is_one_the_cli_has(plugin, kind, output_dir):
    """A command in a sentence may lack a value; what it does name exists."""
    commands = inline_panther_commands((plugin / "README.md").read_text())

    assert (["run", "--config"] in commands) == (kind in SERVICE_KINDS)
    create = ["create", "plugin", "service" if kind in SERVICE_KINDS else "environment"]
    assert (create in commands) == (output_dir is not None)
    for words in commands:
        command = cli
        context = click.Context(cli, info_name="panther")
        while isinstance(command, click.Group):
            _, command, words = command.resolve_command(context, words)
        options = {
            option
            for parameter in command.params
            if isinstance(parameter, click.Option)
            for option in (*parameter.opts, *parameter.secondary_opts)
        }
        assert {word for word in words if word.startswith("-")} <= options
        values = [word for word in words if not word.startswith("-")]
        arguments = [
            parameter
            for parameter in command.params
            if isinstance(parameter, click.Argument)
        ]
        assert len(values) <= len(arguments)
        for argument, value in zip(arguments, values):
            argument.type.convert(value, argument, context)


def test_the_validate_command_accepts_the_plugin(plugin):
    """The README's ``panther plugins validate`` line ends well on the plugin."""
    [words] = [
        words
        for _, words in panther_commands((plugin / "README.md").read_text())
        if words[:2] == ["plugins", "validate"]
    ]

    result = CliRunner().invoke(cli, words)

    assert result.exit_code == 0, result.output
    assert "Plugin structure is valid" in result.output


def test_the_list_command_asks_for_the_plugins_kind(plugin, kind):
    """The README's ``panther plugins list`` line lists plugins of this kind."""
    listed = [
        words[2:]
        for _, words in panther_commands((plugin / "README.md").read_text())
        if words[:2] == ["plugins", "list"]
    ]

    assert listed == [["--type", kind]]


@pytest.mark.parametrize("kind", ENVIRONMENT_KINDS)
def test_each_variable_set_for_a_command_is_one_panther_reads(plugin, monkeypatch):
    """The debug line's variable changes the global configuration."""
    [variables] = [
        variables
        for variables, _ in panther_commands((plugin / "README.md").read_text())
        if variables
    ]
    for name in variables:
        monkeypatch.delenv(name, raising=False)
    without = GlobalConfigBuilder().build({})

    for name, value in variables.items():
        monkeypatch.setenv(name, value)
        assert GlobalConfigBuilder().build({}) != without, name


@pytest.mark.parametrize("kind", ENVIRONMENT_KINDS)
def test_the_methods_that_collect_outputs_are_the_interfaces(plugin):
    """The output section names each method an output collector has to have."""
    readme = (plugin / "README.md").read_text()
    [section] = re.findall(r"^## Output and Reports\n(.*?)^## ", readme, re.M | re.S)

    assert set(re.findall(r"`(\w+)`", section)) == set(
        IOutputCollector.__abstractmethods__
    )


@pytest.mark.parametrize("kind", SERVICE_KINDS)
def test_the_service_readme_says_whether_discovery_scans_the_folder(
    plugin, kind, output_dir, tmp_path
):
    """For a plugin in a folder of its own it names the one to move it into."""
    readme = (plugin / "README.md").read_text()
    scanned = tmp_path / "plugins" / SERVICE_FOLDERS[kind]

    if output_dir is None:
        assert plugin.parent == scanned
        assert f"Plugin discovery scans `{scanned}`" in readme
        assert "Move the plugin's folder" not in readme
    else:
        assert f"Plugin discovery does not scan `{output_dir}`" in readme
        assert f"Move the plugin's folder into\n`{scanned}`" in readme


def test_a_plugin_to_move_is_to_be_renamed_when_its_name_is_taken(plugin, output_dir):
    """The advice to move the folder says what to do when the name is taken."""
    readme = (plugin / "README.md").read_text()

    advice = (
        "If PANTHER already has a plugin of this\n"
        "name, first rename the folder, its `probe.py`, and the name and the\n"
        "class in that file."
    )

    assert ("Move the plugin's folder" in readme) == (output_dir is not None)
    assert (advice in readme) == (output_dir is not None)


@pytest.mark.parametrize("output_dir", ["named folder"], indirect=True)
@pytest.mark.parametrize(
    ("folder", "protocol", "scanned"),
    [
        ("services/iut/minip", "quic", True),
        ("services/iut/quic", None, True),
        ("services/iut/quic", "QUIC", True),
        ("services/iut", "quic", False),
    ],
    ids=[
        "another protocol's folder",
        "no protocol",
        "protocol in capitals",
        "the folder above the protocols",
    ],
)
@pytest.mark.parametrize("through_a_link", [False, True], ids=["typed", "link"])
def test_an_iut_is_called_found_where_discovery_looks(
    output_dir, folder, protocol, scanned, through_a_link, tmp_path
):
    """The folder counts, not the protocol typed or the path that leads to it."""
    named = tmp_path / "plugins" / folder
    named.mkdir(parents=True)
    if through_a_link:
        output_dir.symlink_to(named)
        named = output_dir

    assert ServicePluginTutorial(output_dir=named).create_new_plugin(
        "probe", protocol=protocol
    )

    readme = (named / "probe" / "README.md").read_text()
    assert (f"Plugin discovery scans `{named}`" in readme) == scanned
    assert (f"Plugin discovery does not scan `{named}`" in readme) != scanned


@pytest.mark.parametrize("output_dir", ["named folder"], indirect=True)
def test_an_environment_is_called_found_in_the_other_kinds_folder(
    output_dir, tmp_path, monkeypatch
):
    """Discovery scans both kinds' folders for either kind of environment."""
    named = tmp_path / "plugins/environments/execution_environment"
    replies = iter(ANSWERS["network_environment"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(replies))

    EnvironmentPluginTutorial(output_dir=named).network_environment_tutorial()

    readme = (named / "probe" / "README.md").read_text()
    assert f"Plugin discovery scans `{named}`: PANTHER imports" in readme
    assert "does not scan" not in readme


@pytest.mark.parametrize(
    ("kind", "protocol"),
    [
        ("iut", "quic"),
        ("iut", None),
        ("tester", None),
        ("network_environment", None),
    ],
)
def test_without_a_home_folder_a_named_folder_is_still_filled(
    kind, protocol, tmp_path, monkeypatch
):
    """An installed PANTHER whose user has no home names no folder to move to."""

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: False)
    monkeypatch.setattr(Path, "home", no_home)
    named = tmp_path / "out"
    replies = iter(ANSWERS["network_environment"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(replies))

    if kind in SERVICE_KINDS:
        assert ServicePluginTutorial(output_dir=named).create_new_plugin(
            "probe", kind=kind, protocol=protocol
        )
        assert (named / "probe" / "Dockerfile").is_file()
    else:
        EnvironmentPluginTutorial(output_dir=named).network_environment_tutorial()

    readme = (named / "probe" / "README.md").read_text()
    assert f"Plugin discovery does not scan `{named}`" in readme
    assert "Move the plugin's folder" not in readme


@pytest.mark.parametrize("protocol", [None, "_quic"], ids=["none", "skipped"])
def test_an_iut_without_a_folder_discovery_scans_is_told_the_form(tmp_path, protocol):
    """In a named folder its protocol may be missing, or one discovery skips."""
    tutorial = ServicePluginTutorial(output_dir=tmp_path / "out")

    assert tutorial.create_new_plugin("probe", protocol=protocol)

    readme = (tmp_path / "out" / "probe" / "README.md").read_text()
    assert "/services/iut/<protocol>`, where `panther create plugin" in readme


@pytest.mark.parametrize(
    ("tutorial", "replies"),
    [
        (ServicePluginTutorial, ANSWERS["iut"]),
        (EnvironmentPluginTutorial, ("1", *ANSWERS["network_environment"], "5")),
    ],
    ids=["service", "environment"],
)
def test_a_script_given_a_relative_folder_names_it_in_full(
    tutorial, replies, tmp_path, monkeypatch
):
    """The README's commands work from any folder, the plugin's own included."""
    monkeypatch.chdir(tmp_path)
    script = inspect.getfile(tutorial)
    monkeypatch.setattr(sys, "argv", [script, "--output-dir", "out"])
    left = iter(replies)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(left))

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(script, run_name="__main__")

    assert exit_info.value.code == 0
    plugin = tmp_path / "out" / "probe"
    readme = (plugin / "README.md").read_text()
    assert ["plugins", "validate", str(plugin)] in [
        words for _, words in panther_commands(readme)
    ]
    assert not re.search(r"(?<!/)\bout/probe", readme)


def test_no_file_or_folder_nobody_writes_is_named(plugin):
    """No tests folder, license file or invented output stands in the README."""
    readme = (plugin / "README.md").read_text()

    for absent in (
        "tests/",
        "LICENSE",
        "$PANTHER_OUTPUT/",
        "/path/to",
        "container_id",
        "[repository_url]",
    ):
        assert absent not in readme, absent


@pytest.mark.parametrize("kind", SERVICE_KINDS)
def test_each_module_to_read_is_found(plugin):
    """Each ``python -m pydoc`` line names a module that PANTHER has."""
    readme = (plugin / "README.md").read_text()
    modules = re.findall(r"python -m pydoc ([\w.]+)", readme)

    assert modules
    for module in modules:
        assert importlib.util.find_spec(module), module


@pytest.mark.parametrize("kind", SERVICE_KINDS)
def test_the_image_is_built_from_the_folder_of_the_dockerfile(plugin):
    """``docker build``, after the ``cd`` above it, finds the plugin's Dockerfile."""
    lines = [
        shlex.split(line, comments=True)
        for block in code_blocks((plugin / "README.md").read_text(), "bash")
        for line in block.splitlines()
    ]
    [folder] = [words[1] for words in lines if words[:1] == ["cd"]]
    [context] = [words[-1] for words in lines if words[:2] == ["docker", "build"]]

    assert (Path(folder) / context / "Dockerfile").is_file()


@pytest.mark.parametrize("kind", SERVICE_KINDS)
def test_the_dockerfile_has_the_shipped_services_entrypoint(plugin):
    """A service's Dockerfile starts what is given to it, as the shipped ones do."""
    [entrypoint], [shipped] = (
        re.findall(r"^ENTRYPOINT .*$", path.read_text(), re.M)
        for path in (plugin / "Dockerfile", SHIPPED_DOCKERFILE)
    )

    assert entrypoint == shipped


@pytest.mark.parametrize("kind", SERVICE_KINDS)
def test_the_dockerfile_declares_its_user_as_the_shipped_service_does(plugin):
    """The user a service's Dockerfile changes to is declared first, with a default."""
    generated, shipped = (
        re.findall(r"^(?:ARG|USER) .*USER_N.*$", path.read_text(), re.M)
        for path in (plugin / "Dockerfile", SHIPPED_DOCKERFILE)
    )

    assert generated == shipped


@pytest.mark.parametrize("kind", SERVICE_KINDS)
def test_the_service_readme_asks_for_the_projects_versions(plugin):
    """The README's Python and omegaconf versions are the ones PANTHER asks for."""
    pyproject = Path(panther_builder.__file__).with_name("pyproject.toml")
    project = tomllib.loads(pyproject.read_text())["project"]
    [omegaconf] = [
        requirement
        for requirement in project["dependencies"]
        if requirement.startswith("omegaconf")
    ]

    assert re.findall(
        r"Python \d[\d.]*\+|^omegaconf.*$", (plugin / "README.md").read_text(), re.M
    ) == [f"Python {project['requires-python'].removeprefix('>=')}+", omegaconf]


def test_the_log_search_finds_the_plugins_lines_of_a_run(tmp_path, monkeypatch):
    """The execution README's ``grep`` line reads the log an experiment writes."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    replies = iter(ANSWERS["execution_environment"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(replies))
    EnvironmentPluginTutorial(
        output_dir=tmp_path / "plugins"
    ).execution_environment_tutorial()
    readme = (tmp_path / "plugins" / "probe" / "README.md").read_text()
    [search] = [
        line
        for line in "".join(code_blocks(readme, "bash")).splitlines()
        if line.startswith("grep ")
    ]
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "with space")
    with ExperimentManager(config, experiment_name="demo") as manager:
        manager.logger.error("the probe environment failed")

    found = subprocess.run(
        ["/bin/sh", "-c", search],
        env={
            "PATH": "/usr/bin:/bin",
            "PANTHER_OUTPUT_DIR": str(tmp_path / "with space"),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert "the probe environment failed" in found.stdout, (search, found.stderr)

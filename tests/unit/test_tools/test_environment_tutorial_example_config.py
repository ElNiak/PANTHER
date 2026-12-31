"""The environment tutorial's integration example is a config PANTHER runs.

The tutorial's integration step writes ``multi_environment_example.yaml``, an
experiment config whose header names the ``panther run --config`` line that
runs it from the root of the PANTHER checkout, with the file's absolute path
quoted for a shell, beside a plugin communication example. Both go into an
``integration_example`` folder where the tutorial's menus write plugins, never
into the tutorial's own package folder. The step writes only into a folder
that holds nothing but earlier copies of the two examples, and says when it
replaces them: a plugin named ``integration_example`` keeps its folder, and
a file or a dangling link where the folder goes is refused as no folder. The
config must load through ``load_full_config`` with nothing left over, and its
execution environment entry must use only fields its plugin's config class
declares: the loader keeps an unknown entry field as an unread extra, so a
misspelled key would load and then never be read.
"""

import ast
import importlib
import inspect
import os
import shlex
from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.tools.plugins import plugin_creator
from panther.tools.plugins.environments.tutorials.tutorial import (
    EnvironmentPluginTutorial,
)

EXAMPLE = "multi_environment_example.yaml"

#: The tutorial module's own package folder, which the step must not write.
PACKAGE_FOLDER = Path(inspect.getfile(EnvironmentPluginTutorial)).parent


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Point HOME at a scratch directory while the loader runs."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def package_folder_listing():
    """List the tutorial's package folder, byte-code left out.

    Each file carries its modification time, so a step that writes a file
    again, as an earlier step did, changes the listing too. A folder carries
    none: byte-code written into it would change its time.

    Returns:
        Each path under the folder, relative to it, with a file's
        modification time in nanoseconds (None for a folder), sorted.
    """
    return sorted(
        (
            path.relative_to(PACKAGE_FOLDER).as_posix(),
            path.stat().st_mtime_ns if path.is_file() else None,
        )
        for path in PACKAGE_FOLDER.rglob("*")
        if "__pycache__" not in path.relative_to(PACKAGE_FOLDER).parts
    )


def run_integration_step(output_dir):
    """Run the tutorial's integration step and check its package folder.

    Args:
        output_dir: The tutorial's output folder, or None for its default.
    """
    before = package_folder_listing()

    EnvironmentPluginTutorial(output_dir=output_dir).integration_tutorial()

    assert package_folder_listing() == before


def example_folder(output_dir):
    """Run the integration step into an output folder and return its examples.

    Args:
        output_dir: The tutorial's output folder.

    Returns:
        The ``integration_example`` folder the step wrote.
    """
    run_integration_step(output_dir)
    return output_dir / "integration_example"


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


def test_the_integration_example_config_loads(tmp_path):
    """The example file loads into one test with its environments and services."""
    path = example_folder(tmp_path / "out") / EXAMPLE
    raw = yaml.safe_load(path.read_text())
    assert isinstance(raw, dict) and sorted(raw) == ["tests"], raw

    _, experiment = ConfigurationManager().load_full_config(str(path))
    [test] = experiment.tests

    assert not experiment.model_extra, sorted(experiment.model_extra)
    assert not test.model_extra, sorted(test.model_extra)
    assert test.network_environment.type == "docker_compose"
    assert [entry.type for entry in test.execution_environment] == ["gperf_cpu"]
    assert sorted(test.services) == ["quic_client", "quic_server"]
    assert test.services["quic_client"].protocol.target == "quic_server"


def test_the_execution_environment_entries_use_declared_fields(tmp_path):
    """Each execution environment entry names only fields its plugin declares.

    The registry is read after a load, which registers the plugins' config
    classes, and through the module loaded at call time.
    """
    path = example_folder(tmp_path / "out") / EXAMPLE
    ConfigurationManager().load_full_config(str(path))
    decorators = importlib.import_module("panther.plugins.core.plugin_decorators")

    [test] = yaml.safe_load(path.read_text())["tests"]
    entries = test["execution_environment"]
    assert entries
    for entry in entries:
        config_class = decorators.get_config_model(
            entry["type"], "execution_environment"
        )
        assert config_class is not None, entry["type"]
        unknown = sorted(set(entry) - set(config_class.model_fields))
        assert not unknown, (entry["type"], config_class.__name__, unknown)


def test_the_example_names_the_command_that_runs_it(tmp_path):
    """The header runs the file by its quoted absolute path from the checkout root.

    The output folder's path holds a space, so the quoted path differs from
    the bare one.
    """
    path = example_folder(tmp_path / "with space") / EXAMPLE
    comments = [line for line in path.read_text().splitlines() if line.startswith("#")]
    quoted = shlex.quote(str(path.resolve()))
    assert quoted.startswith("'")

    assert any(
        line.endswith(f"panther run --config {quoted}") for line in comments
    ), comments
    assert any("root of the PANTHER checkout" in line for line in comments), comments
    assert [line for line in comments if "this folder" in line] == []


def test_without_an_output_dir_the_examples_go_beside_the_environment_plugins(
    tmp_path, monkeypatch
):
    """With no output folder the step writes into the environment plugin folder."""
    plugin_root = tmp_path / "plugins"
    monkeypatch.setattr(
        plugin_creator, "get_plugin_root", lambda *args, **kwargs: plugin_root
    )

    run_integration_step(None)

    folder = plugin_root / "environments" / "integration_example"
    assert sorted(path.name for path in folder.iterdir()) == [
        "communication_example.py",
        EXAMPLE,
    ]


def test_the_communication_example_class_docstring_is_its_description(tmp_path):
    """The communication example's class docstring holds only its description."""
    source = (example_folder(tmp_path / "out") / "communication_example.py").read_text()
    [class_node] = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == "CommunicatingEnvironment"
    ]

    assert ast.get_docstring(class_node) == (
        "Example environment plugin that communicates with other plugins."
    )


def test_the_step_leaves_a_plugin_named_integration_example_alone(
    tmp_path, monkeypatch, capsys
):
    """A plugin the network menu named integration_example keeps its folder as is."""
    replies = iter(["integration_example", ""])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(replies))
    tutorial = EnvironmentPluginTutorial(output_dir=tmp_path)
    tutorial.network_environment_tutorial()
    folder = tmp_path / "integration_example"
    written = folder_contents(folder)
    assert "integration_example.py" in written
    capsys.readouterr()

    run_integration_step(tmp_path)

    assert folder_contents(folder) == written
    assert f"❌ {folder} holds files other than the integration examples" in (
        capsys.readouterr().out
    )


def test_a_second_step_says_it_replaces_the_earlier_examples(tmp_path, capsys):
    """Running the step again replaces the two examples and says so.

    One example is edited before the second step, which must write it again.
    """
    folder = example_folder(tmp_path)
    first = folder_contents(folder)
    assert "Replacing" not in capsys.readouterr().out
    (folder / EXAMPLE).write_text("edited\n")

    run_integration_step(tmp_path)

    assert folder_contents(folder) == first
    assert (
        f"Replacing the earlier integration examples in {folder}: "
        f"communication_example.py, {EXAMPLE}"
    ) in capsys.readouterr().out


def test_the_step_refuses_a_file_where_its_folder_goes(tmp_path, capsys):
    """A file standing where the examples' folder goes is left as it is."""
    in_the_way = tmp_path / "integration_example"
    in_the_way.write_text("mine\n")

    run_integration_step(tmp_path)

    assert in_the_way.read_text() == "mine\n"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["integration_example"]
    assert (
        f"❌ {in_the_way} is not a folder: nothing is written there"
        in capsys.readouterr().out
    )


def test_the_step_refuses_a_dangling_link_where_its_folder_goes(tmp_path, capsys):
    """A link to a folder that is gone is refused, not followed into a crash."""
    in_the_way = tmp_path / "integration_example"
    try:
        os.symlink(tmp_path / "gone", in_the_way)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"no symbolic link can be made here: {error}")

    run_integration_step(tmp_path)

    assert in_the_way.is_symlink() and not in_the_way.exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["integration_example"]
    assert (
        f"❌ {in_the_way} is not a folder: nothing is written there"
        in capsys.readouterr().out
    )

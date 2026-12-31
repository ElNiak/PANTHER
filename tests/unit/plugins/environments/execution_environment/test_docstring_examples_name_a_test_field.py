"""Each execution-environment plugin's docstring YAML example loads as that plugin.

PANTHER's loader keeps a test key it does not know as an unread extra field and
only logs a warning about it, and a plugin's config class keeps an unknown entry
field as well. So an example with a misspelled key loads, then runs no
execution environment or runs one without the misspelled setting. Every plugin
found in the execution_environment package must carry one example; each example
is loaded through ``load_full_config``, and each of its entries must select that
plugin, through the config class the plugin registered, with only fields that
class declares. The docstring's list of inherited fields is also held to the
base model: each name it lists must be a field of ExecutionEnvironmentConfig.
"""

import importlib
import importlib.util
import textwrap
from pathlib import Path

import pytest
import yaml

import panther.plugins.environments.execution_environment as execution_environment
from panther.config import ConfigurationManager
from panther.config.core.models.environment import ExecutionEnvironmentConfig

MARKER = "Example YAML::"

INHERITED = "Inherited fields from ``ExecutionEnvironmentConfig``:"

# The directories PANTHER's plugin scan skips in a plugin type directory.
NOT_PLUGINS = {"mixins", "utils", "__pycache__", "tests", "base"}

SERVICES = {
    "server": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    }
}


def _plugin_names():
    """Name each plugin directory of the execution_environment package.

    The rule is PANTHER's plugin scan's: a directory not named with a leading
    ``_`` or ``.`` and not one of the scan's skipped names, holding
    ``<name>/<name>.py``, the file the scan imports.
    """
    root = Path(execution_environment.__file__).parent
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir()
        and not path.name.startswith(("_", "."))
        and path.name not in NOT_PLUGINS
        and (path / f"{path.name}.py").is_file()
    )


PLUGINS = _plugin_names()


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Point HOME at a scratch directory while the loader runs."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _example_class(name):
    """Return the one config class in the plugin's config_schema with an example."""
    module_name = f"{execution_environment.__name__}.{name}.config_schema"
    assert (
        importlib.util.find_spec(module_name) is not None
    ), f"plugin {name!r} has no config_schema module"
    module = importlib.import_module(module_name)
    classes = [
        attr
        for attr in vars(module).values()
        if isinstance(attr, type)
        and attr.__module__ == module_name
        and MARKER in (attr.__doc__ or "")
    ]
    assert len(classes) == 1, (
        f"plugin {name!r}: expected one config class with an {MARKER!r} block, "
        f"found {[cls.__name__ for cls in classes]}"
    )
    return classes[0]


def _registered_config(name):
    """Return the config class the plugin registered, from the loaded decorator module.

    A test that purges panther's modules from sys.modules leaves a name imported
    at collection bound to the old module, whose registry later imports do not
    fill; looking the module up at call time reads the registry they fill.
    """
    decorators = importlib.import_module("panther.plugins.core.plugin_decorators")
    return decorators.get_config_model(name, "execution_environment")


def _example_yaml(doc: str):
    """Parse the indented block that follows the docstring's example marker."""
    block = doc.split(MARKER, 1)[1]
    lines = []
    base = 0
    started = False
    for line in block.splitlines()[1:]:
        if not line.strip():
            if started:
                lines.append("")
            continue
        indent = len(line) - len(line.lstrip())
        if not started:
            base = indent
            started = True
        if indent < base:
            break
        lines.append(line)
    return yaml.safe_load(textwrap.dedent("\n".join(lines)))


def _inherited_names(doc: str):
    """Return the field names listed in the docstring's inherited-fields block.

    The block is the run of lines after the header, past any blank lines that
    open it, up to the first blank line after its bullets. Each of its lines
    must be a bullet of the form "- ``name``: description".
    """
    block = doc.split(INHERITED, 1)[1]
    names = []
    for line in block.splitlines()[1:]:
        text = line.strip()
        if not text:
            if names:
                break
            continue
        assert text.startswith("- ``") and text.count("``") >= 2, (
            f"not a '- ``name``' bullet in the {INHERITED!r} block",
            line,
        )
        names.append(text.split("``")[1])
    return names


def test_the_package_has_plugins():
    """The execution_environment package yields plugins to check."""
    assert PLUGINS, "no plugin directory found in the execution_environment package"


@pytest.mark.parametrize("name", PLUGINS)
def test_the_example_loads_as_its_plugin(name, tmp_path):
    """The plugin's example loads through PANTHER's loader and selects the plugin."""
    cls = _example_class(name)
    example = _example_yaml(cls.__doc__)
    assert isinstance(example, dict) and example, f"plugin {name!r}: empty example"
    assert set(example) == {"execution_environment"}, (
        f"plugin {name!r}: the example sets more than execution_environment",
        sorted(example),
    )
    entries = example.get("execution_environment")
    assert isinstance(entries, list) and entries, (
        f"plugin {name!r}: the example's execution_environment is not a "
        f"non-empty list",
        example,
    )
    for entry in entries:
        assert isinstance(entry, dict), (name, entry)
        unknown = sorted(set(entry) - set(cls.model_fields))
        assert not unknown, (name, cls.__name__, unknown)

    test = {
        "name": "example",
        "network_environment": {"type": "docker_compose"},
        "services": SERVICES,
        **example,
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump({"tests": [test]}))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    [loaded] = experiment.tests

    assert not loaded.model_extra, (name, sorted(loaded.model_extra))
    types = [entry.type for entry in loaded.execution_environment]
    assert types == [name] * len(entries), (name, types)
    registered = _registered_config(name)
    assert registered is cls, (
        name,
        registered,
        hex(id(registered)),
        cls,
        hex(id(cls)),
    )


@pytest.mark.parametrize("name", PLUGINS)
def test_the_inherited_fields_are_model_fields(name):
    """Every field the docstring lists as inherited is a field of the base model."""
    cls = _example_class(name)
    assert issubclass(cls, ExecutionEnvironmentConfig), (name, cls.__name__)
    doc = cls.__doc__ or ""
    assert INHERITED in doc, f"plugin {name!r}: no {INHERITED!r} block"
    names = _inherited_names(doc)
    assert names, f"plugin {name!r}: the {INHERITED!r} block lists no field"
    base_fields = ExecutionEnvironmentConfig.model_fields
    unknown = [field for field in names if field not in base_fields]
    assert not unknown, (name, cls.__name__, unknown)

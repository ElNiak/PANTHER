"""``panther plugins params NAME`` shows the fields of the plugin's config model.

Every case runs the real click command through CliRunner. The plugin's type
comes from plugin discovery (``ConfigurationManager.get_plugin_metadata``) and
its fields from the schema registry (``get_plugin_schemas``). The plugin manager
and Docker builder are singletons: each case resets both before and after, and
Docker is pointed at a socket that does not exist. Each case runs under a
temporary HOME, and the build variables the builder sets in os.environ are put
back after it.
"""

import collections
import json
import os
import queue
import re
import sys
import typing
from pathlib import Path
from typing import (
    Annotated,
    Any,
    Callable,
    Dict,
    Generic,
    List,
    Literal,
    NewType,
    Optional,
    ParamSpec,
    Tuple,
    TypeVar,
    Union,
)

import pytest
import typing_extensions
from click.testing import CliRunner
from pydantic import BaseModel, ConfigDict

from panther.cli.core.main import cli
from panther.config.core.manager import ConfigurationManager
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.plugins.core.plugin_decorators import (
    clear_decorated_plugins,
    get_decorated_plugins,
    register_plugin,
    restore_decorated_plugins,
)
from panther.plugins.core.plugin_discovery import PluginDiscovery
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.plugin_manager import PluginManager
from panther.plugins.services.iut.quic.picoquic.config_schema import PicoquicConfig

DEVELOPER_HOME = Path.home()
#: The build variables a Docker builder sets in os.environ when it is built. It
#: can also set DOCKER_HOST, but only when DOCKER_HOST is unset: the fixture sets
#: it to a dead socket through a MonkeyPatch of its own, which gives DOCKER_HOST
#: its value back after the case.
BUILD_VARIABLES = ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE")
DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
UserId = NewType("UserId", int)
P = ParamSpec("P")
T = TypeVar("T")
T_co = TypeVar("T_co", covariant=True)


class Hook(Generic[P]):
    """A generic over a ParamSpec, written with an argument list in brackets."""


@pytest.fixture(autouse=True)
def fresh_plugin_manager(tmp_path_factory):
    """Give each case its own plugin manager, with no Docker daemon to reach.

    The case runs under a temporary HOME, so the Docker builder's ``~/.panther``
    is made there, and the build variables the builder sets in os.environ get
    back the values they had before the case, even if a reset raises.

    HOME and DOCKER_HOST are set through a MonkeyPatch of their own, not the
    ``monkeypatch`` fixture, which this fixture does not request. A case's
    ``monkeypatch.undo()`` therefore leaves both as this fixture set them, and a
    case's own ``monkeypatch`` patches are undone before this fixture puts HOME
    and DOCKER_HOST back.
    """
    before = {name: os.environ.get(name) for name in BUILD_VARIABLES}
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
        patcher.setenv("HOME", str(tmp_path_factory.mktemp("home")))
        PluginManager.reset_singleton()
        DockerBuilder.reset_singleton()
        yield
        try:
            try:
                PluginManager.reset_singleton()
            finally:
                DockerBuilder.reset_singleton()
        finally:
            for name, value in before.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


@pytest.fixture
def plugin_registry():
    """Let a case change the plugin registry, and put the registry back after.

    A plugin module registers itself once, when it is first imported. One discovery
    runs before the snapshot, so every plugin module is imported by then: a module
    first imported inside the case would register after the snapshot and be lost
    when it is restored. The plugin manager is reset after that discovery, so the
    case's own command discovers again from the registry as the case leaves it.
    """
    ConfigurationManager().discover_plugins()
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()
    snapshot = get_decorated_plugins()
    yield
    restore_decorated_plugins(snapshot)


def run_params(*arguments):
    """Run ``panther plugins params`` and return its exit code and output lines."""
    result = CliRunner().invoke(cli, ["plugins", "params", *arguments])
    return result.exit_code, result.output.splitlines()


def json_listing(lines):
    """Return the JSON object that ``params --format json`` printed among ``lines``."""
    start = lines.index("{")
    return json.loads("\n".join(lines[start : lines.index("}", start) + 1]))


def listed_types(config_model):
    """Register a plugin whose config model is ``config_model`` and list its types.

    The plugin is an IUT named ``type_spelling_probe``. The caller holds the
    ``plugin_registry`` fixture, which removes it again.

    Args:
        config_model: The pydantic model whose fields the command lists.

    Returns:
        Each field's name, mapped to the type ``params --format json`` gives it.
    """

    @register_plugin(
        plugin_type=PluginType.IUT,
        name="type_spelling_probe",
        config_model=config_model,
    )
    class TypeSpellingProbeManager:
        """A plugin that only carries the config model under test."""

    exit_code, lines = run_params("type_spelling_probe", "--format", "json")
    assert exit_code == 0, lines
    parameters = json_listing(lines)["parameters"]
    return {name: parameter["type"] for name, parameter in parameters.items()}


def test_params_lists_every_field_of_the_config_model():
    """The parameters of picoquic are PicoquicConfig's fields, with type and default."""
    exit_code, lines = run_params("picoquic")

    assert exit_code == 0, lines
    assert "📋 Parameters for plugin: picoquic (iut)" in lines
    listed = [
        match.group(1)
        for match in (re.match(r"^  (\w+) \(", line) for line in lines)
        if match
    ]
    assert sorted(listed) == sorted(PicoquicConfig.model_fields)
    assert "  timeout (int)" in lines
    assert "    Default: 60" in lines


def test_a_matching_type_option_gives_the_same_listing():
    """--type iut for an IUT lists the same parameters."""
    exit_code, lines = run_params("picoquic", "--type", "iut")

    assert exit_code == 0, lines
    assert "📋 Parameters for plugin: picoquic (iut)" in lines
    assert "  timeout (int)" in lines


def test_a_type_option_that_differs_stops_and_names_the_type():
    """--type tester for an IUT stops with a line naming the plugin's type."""
    exit_code, lines = run_params("picoquic", "--type", "tester")

    assert exit_code == 1
    assert "Plugin 'picoquic' has type iut, not tester" in lines


def test_json_format_gives_each_field_type_default_and_description():
    """The JSON listing carries the type and one entry per model field."""
    exit_code, lines = run_params("picoquic", "--format", "json")

    assert exit_code == 0, lines
    data = json_listing(lines)
    assert data["plugin"] == "picoquic"
    assert data["type"] == "iut"
    assert set(data["parameters"]) == set(PicoquicConfig.model_fields)
    assert data["parameters"]["timeout"] == {
        "type": "int",
        "required": False,
        "default": 60,
        "description": PicoquicConfig.model_fields["timeout"].description,
    }


def test_a_plugin_without_a_config_model_says_so(monkeypatch):
    """A known plugin with no registered model prints one line saying so."""
    monkeypatch.setattr(ConfigurationManager, "get_plugin_schemas", lambda self: {})

    exit_code, lines = run_params("picoquic")

    assert exit_code == 0, lines
    assert "No configuration parameters are registered for this plugin" in lines
    assert not any(line.startswith("  timeout (") for line in lines)


def test_an_unknown_name_lists_the_known_plugins():
    """An unknown name exits 1 with a line listing the discovered plugins."""
    exit_code, lines = run_params("no_such_plugin")

    assert exit_code == 1
    [line] = [line for line in lines if line.startswith("Unknown plugin")]
    assert line.startswith("Unknown plugin 'no_such_plugin'. Known plugins: ")
    known = line.split("Known plugins: ")[1].split(", ")
    assert {"picoquic", "docker_compose"} <= set(known)
    assert known == sorted(known)


def test_a_discovery_that_found_nothing_says_so(monkeypatch):
    """With no plugin discovered, one line says so, and no empty known list."""

    def refuse_to_start(*args, **kwargs):
        raise RuntimeError("no plugin manager")

    monkeypatch.setattr("panther.plugins.plugin_manager.PluginManager", refuse_to_start)

    exit_code, lines = run_params("picoquic")

    expected = "Plugin discovery found no plugins, so 'picoquic' cannot be looked up"
    assert exit_code == 1
    assert expected in lines
    assert not any(line.startswith("Unknown plugin") for line in lines)


def test_a_discovery_that_ran_and_found_no_plugin_says_so(plugin_registry, monkeypatch):
    """A discovery that runs and finds no plugin says so, with no empty known list.

    During the command, discovery scans the plugin folders and a plugin manager
    is asked for the plugin. Both are counted from the command's start, so a
    command that prints the same line without asking a plugin manager, such as
    one whose plugin manager failed to start before or after its first scan,
    does not pass.
    """
    clear_decorated_plugins()
    configuration = ConfigurationManager()
    assert configuration.plugin_discovery is not None
    assert configuration.discover_plugins() == {}
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()
    scans = []
    scan = PluginDiscovery.scan_and_import_plugins

    def counted_scan(self, *args, **kwargs):
        scans.append(self)
        return scan(self, *args, **kwargs)

    monkeypatch.setattr(PluginDiscovery, "scan_and_import_plugins", counted_scan)
    lookups = []
    get_plugin = PluginManager.get_plugin

    def counted_get_plugin(self, *args, **kwargs):
        lookups.append(args)
        return get_plugin(self, *args, **kwargs)

    monkeypatch.setattr(PluginManager, "get_plugin", counted_get_plugin)

    exit_code, lines = run_params("picoquic")

    expected = "Plugin discovery found no plugins, so 'picoquic' cannot be looked up"
    assert exit_code == 1
    assert expected in lines
    assert not any(line.startswith("Unknown plugin") for line in lines)
    assert len(scans) >= 1
    assert lookups


def test_a_model_typed_field_names_its_class_without_the_module_path():
    """An Optional model field reads Optional[<class name>], with no module path."""
    exit_code, lines = run_params("docker_compose", "--format", "json")

    assert exit_code == 0, lines
    data = json_listing(lines)
    assert (
        data["parameters"]["auxiliary_network"]["type"]
        == "Optional[AuxiliaryNetworkConfig]"
    )


class EmptyArgumentListFields(BaseModel):
    """Fields whose types hold an empty tuple or an empty argument list."""

    empty: Tuple[()]
    nested_empty: Dict[str, Tuple[()]]
    no_argument_hook: Callable[[], int]


def test_an_empty_tuple_type_reads_as_typing_spells_it(plugin_registry):
    """Tuple[()] keeps its (), and a Callable with no arguments keeps its []."""
    assert listed_types(EmptyArgumentListFields) == {
        "empty": "Tuple[()]",
        "nested_empty": "Dict[str, Tuple[()]]",
        "no_argument_hook": "Callable[[], int]",
    }


class BuiltinEmptyTupleFields(BaseModel):
    """Fields typed by the builtin empty tuple, alone and as an argument."""

    top: tuple[()]
    nested: List[tuple[()]]
    table: dict[str, tuple[()]]
    maybe: Optional[tuple[()]]


def test_a_builtin_empty_tuple_keeps_its_brackets(plugin_registry):
    """tuple[()] reads tuple[()] wherever it stands, never a bare tuple."""
    assert listed_types(BuiltinEmptyTupleFields) == {
        "top": "tuple[()]",
        "nested": "List[tuple[()]]",
        "table": "dict[str, tuple[()]]",
        "maybe": "Optional[tuple[()]]",
    }


class EmptyArgumentGenericFields(BaseModel):
    """Fields typed by builtin and standard-library generics subscripted with ()."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    empty_list: list[()]
    empty_deque: collections.deque[()]


def test_a_generic_with_an_empty_argument_list_reads_bare_with_its_brackets(
    plugin_registry,
):
    """list[()] reads list[()], and collections.deque[()] reads deque[()]."""
    assert listed_types(EmptyArgumentGenericFields) == {
        "empty_list": "list[()]",
        "empty_deque": "deque[()]",
    }


class ParamSpecFields(BaseModel):
    """Fields typed by a ParamSpec generic with an empty and a full argument list."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    no_argument_hook: Optional[Hook[[]]]
    two_argument_hook: Optional[Hook[[int, str]]]
    shorthand_hook: Optional[Hook[int]]


def test_a_param_spec_argument_list_reads_in_brackets(plugin_registry):
    """A ParamSpec generic's argument list reads in brackets, empty or not.

    The shorthand ``Hook[int]`` reads ``Hook[[int]]``, as typing stores it.
    """
    assert listed_types(ParamSpecFields) == {
        "no_argument_hook": "Optional[Hook[[]]]",
        "two_argument_hook": "Optional[Hook[[int, str]]]",
        "shorthand_hook": "Optional[Hook[[int]]]",
    }


class NamedTypeFields(BaseModel):
    """Fields typed by a NewType, an Annotated argument and a typing special form."""

    user: UserId
    optional_user: Optional[UserId]
    labelled_counts: List[Annotated[int, "positive"]]
    two_labels: List[Annotated[int, "low", "high"]]
    labelled_optional_user: List[Annotated[Optional[UserId], "x"]]
    anything: Any


def test_a_new_type_reads_bare_and_annotated_metadata_keeps_its_repr(
    plugin_registry,
):
    """A NewType reads by its own name; Annotated metadata reads as its repr.

    Every metadata item is listed, and the annotated type is spelt in full.
    """
    assert listed_types(NamedTypeFields) == {
        "user": "UserId",
        "optional_user": "Optional[UserId]",
        "labelled_counts": "List[Annotated[int, 'positive']]",
        "two_labels": "List[Annotated[int, 'low', 'high']]",
        "labelled_optional_user": "List[Annotated[Optional[UserId], 'x']]",
        "anything": "Any",
    }


class GenericFields(BaseModel):
    """One field per kind of generic type the listing spells."""

    mode: Literal["fast", "slow"]
    port: int | None
    either: Union[int, str]
    hook: Callable[[int, str], bool]
    any_arguments_hook: Callable[..., int]
    pair: Tuple[int, ...]
    names: list[str]
    table: dict[str, int]


def test_each_kind_of_generic_type_reads_with_its_arguments(plugin_registry):
    """Literal, X | None, Union, Callable, ... and builtin generics keep arguments."""
    assert listed_types(GenericFields) == {
        "mode": "Literal['fast', 'slow']",
        "port": "int | None",
        "either": "Union[int, str]",
        "hook": "Callable[[int, str], bool]",
        "any_arguments_hook": "Callable[..., int]",
        "pair": "Tuple[int, ...]",
        "names": "list[str]",
        "table": "dict[str, int]",
    }


class NoneArgumentFields(BaseModel):
    """Fields whose types hold None, alone and as an argument of each kind."""

    nothing: None
    table: Dict[str, None]
    either: Union[int, str, None]
    hook: Callable[[None], None]
    labelled: List[Annotated[None, "x"]]
    piped: int | str | None


def test_none_reads_none_wherever_it_stands(plugin_registry):
    """None reads None in a generic, a Union, a Callable and Annotated, and alone."""
    assert listed_types(NoneArgumentFields) == {
        "nothing": "None",
        "table": "Dict[str, None]",
        "either": "Union[int, str, None]",
        "hook": "Callable[[None], None]",
        "labelled": "List[Annotated[None, 'x']]",
        "piped": "int | str | None",
    }


class UnprintableMeta(type):
    """A metaclass whose repr fails."""

    def __repr__(cls):
        """Fail, as a library's own metaclass may."""
        raise RuntimeError("no repr")


class Unprintable(metaclass=UnprintableMeta):
    """A class with a name and no repr."""


def test_a_class_whose_repr_fails_reads_by_its_name(plugin_registry):
    """A plain class reads by its name, so its repr is never asked for."""

    class UnprintableField(BaseModel):
        """A field typed by a class that cannot be printed."""

        model_config = ConfigDict(arbitrary_types_allowed=True)

        odd: Unprintable

    assert listed_types(UnprintableField) == {"odd": "Unprintable"}


def test_a_quoted_argument_ending_in_empty_brackets_keeps_its_text(plugin_registry):
    """A string that pydantic leaves unresolved is not read as an empty generic."""
    quoted_row = "pkg.Row[()]"

    class QuotedField(BaseModel):
        """A string argument inside a ParamSpec's argument list."""

        model_config = ConfigDict(arbitrary_types_allowed=True)

        quoted: Optional[Hook[[list[quoted_row]]]]

    assert listed_types(QuotedField) == {
        "quoted": "Optional[Hook[[list[pkg.Row[()]]]]]"
    }


def test_unpack_from_typing_extensions_keeps_its_argument(plugin_registry):
    """An Unpack alias that passes as a TypeVar on Python 3.10 is not one."""

    class UnpackField(BaseModel):
        """An unpacked type written with typing_extensions."""

        model_config = ConfigDict(arbitrary_types_allowed=True)

        unpacked: Hook[[typing_extensions.Unpack[Tuple[int, ...]]]]

    # typing_extensions has an Unpack of its own up to Python 3.11.
    same = typing_extensions.Unpack is getattr(typing, "Unpack", None)
    spelt = "*Tuple[int, ...]" if same else "Unpack[Tuple[int, ...]]"
    assert listed_types(UnpackField) == {"unpacked": f"Hook[[{spelt}]]"}


class TypeVariableFields(BaseModel, Generic[T, T_co]):
    """Fields typed by a TypeVar or a ParamSpec, alone and as an argument."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    value: T
    values: List[T]
    covariant_values: list[T_co]
    maybe: Optional[T]
    hook: Callable[P, T]
    generic_hook: Optional[Hook[P]]
    # P.args has P as its origin and no argument, and is no empty generic.
    listed_args: Hook[[P.args]]


def test_a_type_variable_reads_by_its_name(plugin_registry):
    """A TypeVar or a ParamSpec reads by its name, with no variance sign."""
    assert listed_types(TypeVariableFields) == {
        "value": "T",
        "values": "List[T]",
        "covariant_values": "list[T_co]",
        "maybe": "Optional[T]",
        "hook": "Callable[P, T]",
        "generic_hook": "Optional[Hook[P]]",
        "listed_args": "Hook[[P.args]]",
    }


@pytest.mark.skipif(
    sys.version_info < (3, 11),
    reason="*alias, typing.Unpack and typing.TypeVarTuple need Python 3.11",
)
class TestUnpackedTypesReadWithTheirStar:
    """An unpacked type reads with a star before its bare name.

    ``*alias`` in brackets is a syntax error before Python 3.11, so each case
    takes the unpacked alias from the alias's iterator, which is what the star
    does. On Python 3.11 pydantic hands most of them to the command as
    ``Unpack[alias]``; one in a ParamSpec's argument list stays an unpacked alias.
    """

    def test_an_unpacked_builtin_or_library_generic(self, plugin_registry):
        """*deque[int] and *deque[()] keep the star and lose the module path."""
        deque = collections.deque

        class UnpackedFields(BaseModel):
            """Fields typed by a generic with an unpacked argument."""

            model_config = ConfigDict(arbitrary_types_allowed=True)

            full: queue.Queue[next(iter(deque[int]))]
            empty: queue.Queue[next(iter(deque[()]))]
            no_value: queue.Queue[next(iter(deque[None]))]
            empty_tuple: queue.Queue[next(iter(tuple[()]))]
            any_length: queue.Queue[next(iter(tuple[int, ...]))]
            listed: Optional[Hook[[next(iter(deque[int]))]]]
            listed_empty: Optional[Hook[[next(iter(deque[()]))]]]
            listed_tuple: Optional[Hook[[next(iter(tuple[()]))]]]

        assert listed_types(UnpackedFields) == {
            "full": "Queue[*deque[int]]",
            "empty": "Queue[*deque[()]]",
            "no_value": "Queue[*deque[None]]",
            "empty_tuple": "Queue[*tuple[()]]",
            "any_length": "Queue[*tuple[int, ...]]",
            "listed": "Optional[Hook[[*deque[int]]]]",
            "listed_empty": "Optional[Hook[[*deque[()]]]]",
            "listed_tuple": "Optional[Hook[[*tuple[()]]]]",
        }

    def test_typing_unpack_and_a_generic_over_a_type_variable_tuple(
        self, plugin_registry
    ):
        """Unpack[X] reads *X, and Row[()] reads by the class's bare name."""
        Ts = typing.TypeVarTuple("Ts")
        Unpack = typing.Unpack

        class Row(Generic[Unpack[Ts]]):
            """A generic over any number of types."""

        class VariadicFields(BaseModel):
            """Fields typed by typing.Unpack and by the variadic generic."""

            model_config = ConfigDict(arbitrary_types_allowed=True)

            no_columns: Optional[Row[()]]
            two_columns: Optional[Row[int, None]]
            open_columns: Optional[Row[Unpack[Ts]]]
            unpacked_empty: queue.Queue[Unpack[tuple[()]]]
            unpacked_typing_empty: queue.Queue[Unpack[Tuple[()]]]
            unpacked_any_length: queue.Queue[Unpack[tuple[int, ...]]]

        assert listed_types(VariadicFields) == {
            "no_columns": "Optional[Row[()]]",
            "two_columns": "Optional[Row[int, None]]",
            "open_columns": "Optional[Row[*Ts]]",
            "unpacked_empty": "Queue[*tuple[()]]",
            "unpacked_typing_empty": "Queue[*Tuple[()]]",
            "unpacked_any_length": "Queue[*tuple[int, ...]]",
        }


def test_the_params_command_builds_under_a_temporary_home():
    """The params command's Docker builder keeps its cache in the temporary HOME."""
    exit_code, lines = run_params("picoquic")

    assert exit_code == 0, lines
    assert (Path.home() / ".panther").is_dir()
    cache_file = DockerBuilder.get_instance().image_cache.cache_file
    assert cache_file.parent == Path.home() / ".panther"
    assert not cache_file.is_relative_to(DEVELOPER_HOME / ".panther")


def test_a_cases_monkeypatch_undo_keeps_the_temporary_home_and_dead_docker(
    monkeypatch,
):
    """Undoing the case's own patches keeps the fixture's HOME and DOCKER_HOST."""
    home = Path.home()

    monkeypatch.undo()

    assert Path.home() == home != DEVELOPER_HOME
    assert os.environ.get("DOCKER_HOST") == DEAD_DOCKER_HOST


class TestACaseThatSetsItsOwnHomeLeavesHomeAsItFoundIt:
    """A case's own ``monkeypatch`` of HOME and DOCKER_HOST leaves both as found.

    The class fixture reads HOME and DOCKER_HOST before the case and its
    fixtures, and reads them again once the case is over: the case's own
    patches are undone first, then the fixture's, so neither keeps the
    temporary value of the case or of the fixture.
    """

    @pytest.fixture(scope="class", autouse=True)
    def home_and_docker_host_read_around_the_case(self):
        """Check HOME and DOCKER_HOST read as before the case once it is over."""
        names = ("HOME", "DOCKER_HOST")
        saved = {name: os.environ.get(name) for name in names}
        yield
        left = {name: os.environ.get(name) for name in names}
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        assert left == saved

    def test_a_case_points_home_and_docker_host_elsewhere(self, monkeypatch, tmp_path):
        """The case's own HOME and DOCKER_HOST hold while it runs."""
        monkeypatch.setenv("HOME", str(tmp_path / "case-home"))
        monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-case.sock")

        assert Path.home() == tmp_path / "case-home"


class TestACaseLeavesTheBuildVariablesAsItFoundThem:
    """The params command sets the build variables; the fixture puts them back.

    The class fixture unsets them first, so they are unset again after the case.
    It is set up before the case's own fixtures and torn down after them, so it
    reads the variables once the case is over.
    """

    @pytest.fixture(scope="class", autouse=True)
    def build_variables_unset(self):
        """Unset the build variables, and check they are unset after the case."""
        saved = {name: os.environ.pop(name, None) for name in BUILD_VARIABLES}
        yield
        left = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value
        assert left == dict.fromkeys(BUILD_VARIABLES)

    def test_the_params_command_sets_the_build_variables_while_the_case_runs(self):
        """The params command builds a Docker builder, which sets all three."""
        exit_code, lines = run_params("picoquic")

        assert exit_code == 0, lines
        assert {name: os.environ.get(name) for name in BUILD_VARIABLES} == {
            name: "1" for name in BUILD_VARIABLES
        }


class TestACasePutsBackTheBuildVariablesItFoundSet:
    """A build variable set before the case has its value again after it.

    The class fixture sets each build variable to "0" before the case and its
    fixtures, and reads them once the case is over.
    """

    @pytest.fixture(scope="class", autouse=True)
    def build_variables_set_to_zero(self):
        """Set the build variables to "0", and check they are "0" after the case."""
        saved = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        os.environ.update(dict.fromkeys(BUILD_VARIABLES, "0"))
        yield
        left = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        assert left == dict.fromkeys(BUILD_VARIABLES, "0")

    def test_the_params_command_sets_the_build_variables_over_the_values_found(
        self,
    ):
        """The params command's Docker builder sets all three to "1" in the case."""
        exit_code, lines = run_params("picoquic")

        assert exit_code == 0, lines
        assert {name: os.environ.get(name) for name in BUILD_VARIABLES} == {
            name: "1" for name in BUILD_VARIABLES
        }

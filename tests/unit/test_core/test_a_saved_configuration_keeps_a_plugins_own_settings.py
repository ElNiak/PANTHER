"""A run's saved configuration files hold the settings only a plugin declares.

``experiment_config.yaml`` and each test's ``test_config.yaml`` are written from
the loaded configuration. A test declares its services as ``ServiceConfig``, and
pydantic dumps a value by its declared class, so the settings that a plugin's
own config class adds, such as the test an Ivy tester runs, need a step of their
own. These tests save a configuration as a run does, load the saved file again
and compare: the objects, which own settings count as set, and the run commands
of the QUIC implementations.

An own setting that nobody set and that holds its default is in neither file,
and a comment at the end of both says so. A setting that cannot stand in a file
is named there and in a warning.
"""

import dataclasses
import enum
import importlib.util
import itertools
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Set

import pytest
import yaml
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    model_serializer,
)

from panther.config import ConfigurationManager
from panther.config.core.models import ExperimentConfig, GlobalConfig
from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import PathsConfig
from panther.config.core.models.service import ServiceConfig
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.core import plugin_decorators
from panther.plugins.plugin_manager import PluginManager

REPOSITORY = Path(__file__).resolve().parents[3]
SHIPPED = REPOSITORY / "experiment-config"
QUIC = REPOSITORY / "panther" / "plugins" / "services" / "iut" / "quic"

#: The shipped files that no load takes: a refused example, and two whose test
#: names no service
REFUSED = [
    "base/experiment_config_with_observers.yaml",
    "examples/debugging/error_only_logging_example.yaml",
    "examples/invalid.yaml",
]
LOADED = 47

DEFAULTS_COMMENT = [
    "# A plugin's setting that this file neither holds nor names had its default;",
    "# a service's version settings come from the version file that protocol.version"
    " names.",
]

# The panther_ivy tester is an optional submodule. find_spec imports the parent
# package first, and raises when the submodule's folder does not exist at all;
# a module missing anywhere else still raises
IVY_TESTER_PACKAGE = "panther.plugins.services.testers.panther_ivy"
try:
    IVY_TESTER_MISSING = (
        importlib.util.find_spec(f"{IVY_TESTER_PACKAGE}.panther_ivy") is None
    )
except ModuleNotFoundError as error:
    if error.name != IVY_TESTER_PACKAGE:
        raise
    IVY_TESTER_MISSING = True

needs_the_ivy_tester = pytest.mark.skipif(
    IVY_TESTER_MISSING, reason="the panther_ivy submodule is not checked out"
)

#: One service of a plugin's config class, with settings only that class has
WITH_OWN_SETTINGS = [
    pytest.param(
        "panther_ivy",
        "testers",
        {
            "test": "quic_server_test_stream",
            "internal_iterations_per_test": 3,
            "use_system_models": True,
            "build_mode": "rel-lto",
            "z3_source": "pip",
            "optimization_level": "O0",
        },
        marks=needs_the_ivy_tester,
    ),
    (
        "aioquic",
        "iut",
        {
            "server_certificate": "/my/cert.pem",
            "server_private_key": "/my/key.pem",
            "client_insecure": False,
            "secrets_log": None,
            "verbose": True,
        },
    ),
    ("lsquic", "iut", {"doc_root": "/srv", "idle_timeout": 7}),
    ("picoquic", "iut", {"alpn": "hq-interop"}),
    ("quant", "iut", {"server_root": "/srv", "request_path": "/a?token=own-token"}),
]

WITHOUT_OWN_SETTINGS = [
    ("mvfst", "quic"),
    ("picoquic_shadow", "quic"),
    ("quic_go", "quic"),
    ("quiche", "quic"),
    ("quinn", "quic"),
    ("frr_bgp", "bgp"),
    ("ping_pong", "minip"),
]


class Level(enum.Enum):
    """A setting's levels; not a str enum."""

    HIGH = "high"
    LOW = "low"


class Item(BaseModel):
    """A model that an own setting holds."""

    size: int = 1
    hidden: SecretStr = SecretStr("own-default")


class LargeItem(Item):
    """A subclass of the declared one."""

    colour: str = "red"


class LooseModel(BaseModel):
    """A model that takes undeclared keys."""

    model_config = ConfigDict(extra="allow")


@dataclasses.dataclass
class Holder:
    """A dataclass that an own setting holds."""

    inner: Any


class WithoutText:
    """A value whose text cannot be had."""

    def __str__(self):
        """Fail, with no ValueError."""
        raise RuntimeError("no text")


class NotComparable:
    """A value that cannot be compared."""

    def __eq__(self, other):
        """Fail, with no ValueError."""
        raise RuntimeError("no comparison")

    def __str__(self):
        """Give the text that a saved file holds."""
        return "not comparable"


HOLDS_ITSELF = []
HOLDS_ITSELF.append(HOLDS_ITSELF)


class ProbeConfig(ServiceConfig):
    """A plugin's config class with an own setting of each kind."""

    text: str = "a"
    unset: Optional[str] = None
    unset_but_not_optional: str = None
    level: Level = Level.HIGH
    folder: Path = Path("/srv")
    names: Set[str] = {"a"}
    nested: Dict[str, Any] = Field(default_factory=dict)
    anything: Any = None
    raw: bytes = b"\xff"
    hidden: SecretStr = SecretStr("own-default")
    excluded: str = Field("own-default", exclude=True)
    api_token: str = ""
    item: Item = Field(default_factory=Item)
    items: Dict[int, Item] = Field(default_factory=dict)
    renamed: int = Field(1, alias="spelled")
    two_names: int = Field(1, validation_alias=AliasChoices("name_a", "name_b"))
    from_a_list: int = Field(1, validation_alias=AliasPath("numbers", 0))
    loose: LooseModel = Field(default_factory=LooseModel)


class DropsItsSetting(ServiceConfig):
    """A plugin's config class whose own dump lacks its setting."""

    text: str = "a"

    @model_serializer
    def _dump(self):
        return {}


def _no_default():
    raise RuntimeError("no default")


class WithoutDefault(ServiceConfig):
    """A plugin's config class whose setting has a default that cannot be made."""

    text: str = Field(default_factory=_no_default)


class ProbePaths(PathsConfig):
    """A class for the global configuration's paths, with an own setting."""

    hidden: SecretStr = SecretStr("own-default")


class ProbeEnvironment(ExecutionEnvironmentConfig):
    """An execution environment's config class with an own setting."""

    depth: int = 1


OWN_NAMES = (set(ProbeConfig.model_fields) - set(ServiceConfig.model_fields)) | {
    "spelled",
    "name_a",
    "name_b",
}


def _service(name, kind="iut", protocol="quic", role="server", **settings):
    return {
        "implementation": {"name": name, "type": kind},
        "protocol": {"name": protocol, "role": role},
        **settings,
    }


def _probe(**settings):
    return ProbeConfig(**_service("probe", **settings))


def _test(service, name="t", **test):
    return TestConfig(
        name=name,
        network_environment={"type": "docker_compose"},
        services={"one": service},
        **test,
    )


def _experiment(service, **test):
    return ExperimentConfig(tests=[_test(service, **test)])


def _holds(data, name):
    """Tell whether data has a value at a dotted name."""
    for key in name.split("."):
        if key not in data:
            return False
        data = data[key]
    return True


def _load(path):
    return ConfigurationManager().load_full_config(str(path))


def _own_settings_set(service):
    """Name the settings of a plugin's class that count as set.

    The typed version is no such setting: each load makes it from the version file.
    """
    own = set(type(service).model_fields) - set(ServiceConfig.model_fields)
    return (service.model_fields_set & own) - {"version"}


def _differences(ran, again):
    """Name each service that a second load does not give as the first one did."""
    return [
        f"{one.name}/{name}"
        for one, two in zip(ran.tests, again.tests, strict=True)
        for name in one.services
        if one.services[name] != two.services[name]
        or _own_settings_set(one.services[name])
        != _own_settings_set(two.services[name])
    ]


class Warnings(logging.Handler):
    """Keeps the text of each warning a logger gives."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.texts = []

    def emit(self, record):
        self.texts.append(record.getMessage())


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """Run with a fresh HOME and a DOCKER_HOST nothing listens on.

    A test then reads no user file and reaches no Docker daemon.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def manager(real_experiment_manager):
    """Return the fixture's dry-run manager, cleaned up after the test."""
    yield real_experiment_manager
    real_experiment_manager.cleanup()


@pytest.fixture
def warned(manager):
    """Return the list of the texts the manager warns with."""
    kept = Warnings()
    manager.logger.addHandler(kept)
    yield kept.texts
    manager.logger.removeHandler(kept)


@pytest.fixture
def save(manager):
    """Return a function that saves an experiment and gives the file's path."""

    def _save(experiment, global_config=None):
        manager.experiment_config = experiment
        if global_config is not None:
            manager.global_config = global_config
        manager._save_configuration()
        return manager.experiment_dir / "experiment_config.yaml"

    return _save


@pytest.fixture
def save_test(manager, tmp_path):
    """Return a function that saves a run's only test and gives the file's path."""

    def _save_test(test):
        manager.experiment_config = ExperimentConfig(tests=[test])
        manager._save_test_configuration(test, tmp_path / "t")
        return tmp_path / "t" / "test_config.yaml"

    return _save_test


def _is_comment(line):
    return line.startswith("#")


@pytest.fixture
def save_both(save, save_test):
    """Return a function that saves a one-service experiment in both files.

    It gives, for each file, the service's data and the comments that end the file.
    """

    def _save_both(experiment):
        texts = [
            path.read_text(encoding="utf-8")
            for path in (save(experiment), save_test(experiment.tests[0]))
        ]
        services = [
            yaml.safe_load(text)["tests"][0]["services"]["one"] for text in texts
        ]
        comments = [
            list(itertools.takewhile(_is_comment, reversed(text.splitlines())))[::-1]
            for text in texts
        ]
        return list(zip(services, comments))

    return _save_both


@pytest.fixture
def loaded(tmp_path):
    """Return a function that loads an experiment with the given services."""

    def _loaded(**services):
        path = tmp_path / "given.yaml"
        test = {
            "name": "t",
            "network_environment": {"type": "docker_compose"},
            "services": services,
        }
        given = {"paths": {"output_dir": str(tmp_path / "outputs")}, "tests": [test]}
        path.write_text(yaml.safe_dump(given), encoding="utf-8")
        return _load(path)[1]

    return _loaded


@pytest.mark.parametrize(("name", "kind", "settings"), WITH_OWN_SETTINGS)
def test_a_plugins_own_settings_are_saved_as_typed_and_load_again(
    loaded, save, save_both, name, kind, settings
):
    experiment = loaded(one=_service(name, kind, **settings))
    service = experiment.tests[0].services["one"]
    own = set(type(service).model_fields) - set(ServiceConfig.model_fields)

    for saved, comments in save_both(experiment):
        assert {key: saved[key] for key in own & set(saved)} == settings
        assert comments == DEFAULTS_COMMENT
    assert _differences(experiment, _load(save(experiment))[1]) == []


@pytest.mark.parametrize(("name", "protocol"), WITHOUT_OWN_SETTINGS)
def test_control_a_plugins_service_without_own_settings_loads_again(
    loaded, save, name, protocol
):
    """Holds without the step for own settings too."""
    experiment = loaded(one=_service(name, protocol=protocol))
    assert type(experiment.tests[0].services["one"]) is not ServiceConfig

    assert _differences(experiment, _load(save(experiment))[1]) == []


def test_every_shipped_configuration_that_loads_loads_again_as_it_ran(save, save_test):
    refused, compared, differ = [], [], []
    for path in sorted(SHIPPED.rglob("*.yaml")):
        name = path.relative_to(SHIPPED).as_posix()
        try:
            ran = _load(path)
        except ValueError:
            refused.append(name)
            continue
        compared.append(name)
        again = _load(save(ran[1], ran[0]))
        if again != ran or _differences(ran[1], again[1]):
            differ.append(name)
        # Each test's own file gives that test, with the same global settings
        for test in ran[1].tests:
            alone = ran[1].model_copy(update={"tests": [test]})
            again = _load(save_test(test))
            if again != (ran[0], alone) or _differences(alone, again[1]):
                differ.append(f"{name}: {test.name}")

    assert differ == []
    assert "base/experiment_config_example_minimal.yaml" in compared
    if not IVY_TESTER_MISSING:
        # A shipped file added or removed changes these
        assert refused == REFUSED
        assert len(compared) == LOADED


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


def _commands_and_warnings(path, folder):
    """Give the run command and the warnings of each service of a file's one test."""
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    global_config, experiment = _load(path)
    [test] = experiment.tests
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("saved-configuration-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = event_manager
    host.emitter_registry = EmitterRegistry(event_manager)
    host.plugin_manager = PluginManager(
        plugin_directories=None,
        event_manager=event_manager,
        global_config=global_config,
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(folder)
    host.setup_services()
    given = {}
    for service_manager in host.service_managers:
        kept = Warnings()
        service_manager.logger.addHandler(kept)
        command = service_manager.generate_run_command()
        service_manager.logger.removeHandler(kept)
        given[service_manager.service_name] = (command, kept.texts)
    return given


@pytest.fixture
def run_a_pair_again(loaded, save, save_test, tmp_path):
    """Return a function that runs a pair as given and from both its saved files.

    It gives the server's command and warnings from the given file, and whether
    those of both services are the same from each saved one.
    """

    def _run(name, **settings):
        client = _service(name, role="client")
        client["protocol"]["target"] = "server"
        experiment = loaded(server=_service(name, **settings), client=client)
        ran = _commands_and_warnings(tmp_path / "given.yaml", tmp_path / "ran")
        again = [
            _commands_and_warnings(path, tmp_path / "again")
            for path in (save(experiment), save_test(experiment.tests[0]))
        ]
        assert sorted(ran) == ["client", "server"]
        command, warnings = ran["server"]
        return str(command), "\n".join(warnings), again == [ran, ran]

    return _run


@pytest.mark.parametrize(
    "name", [path.parent.name for path in sorted(QUIC.glob("*/config_schema.py"))]
)
def test_control_a_saved_default_quic_pair_runs_the_same_commands(
    run_a_pair_again, name
):
    """Holds without the step for own settings too: it must not write the defaults.

    lsquic passes an option, and aioquic warns, for each switch that counts as set.
    """
    command, warnings, same = run_a_pair_again(name)

    assert same
    assert "support_push" not in command
    assert "enable_http3" not in warnings


@pytest.mark.parametrize(
    ("name", "settings", "in_command", "in_warnings"),
    [
        ("lsquic", {"enable_push": True}, "support_push=1", ""),
        ("aioquic", {"enable_http3": True}, "", "enable_http3"),
        (
            "aioquic",
            {
                "server_certificate": "/my/cert.pem",
                "server_private_key": "/my/key.pem",
            },
            "/my/key.pem",
            "",
        ),
    ],
)
def test_a_saved_quic_pair_with_own_settings_runs_the_same_commands(
    run_a_pair_again, name, settings, in_command, in_warnings
):
    command, warnings, same = run_a_pair_again(name, **settings)

    assert same
    assert in_command in command
    assert in_warnings in warnings


VERSION_BLOCK = {
    "version": "mine",
    "server": {
        "binary": {"dir": "/opt/mine", "name": "./my_server"},
        "network": {"port": 7777},
    },
}


def test_a_version_block_without_a_version_file_runs_the_same_program(
    loaded, save, tmp_path, monkeypatch
):
    """With no protocol registered no file is picked: only the block says what runs."""
    monkeypatch.setattr(plugin_decorators, "get_protocol_plugins", dict)
    experiment = loaded(
        one=_service("ping_pong", protocol="custom", version=VERSION_BLOCK)
    )
    path = save(experiment)

    ran = _commands_and_warnings(tmp_path / "given.yaml", tmp_path / "ran")

    assert "./my_server" in str(ran)
    assert _commands_and_warnings(path, tmp_path / "again") == ran
    assert _load(path)[1].tests == experiment.tests


def test_control_a_version_block_with_a_version_file_is_not_saved_twice(
    loaded, save, save_both
):
    """Holds without the step for own settings too: it must not write the version."""
    experiment = loaded(
        one=_service("ping_pong", protocol="minip", version=VERSION_BLOCK)
    )

    for saved, _ in save_both(experiment):
        assert "version" not in saved
        settings = saved["implementation"]["version_config"]
        assert settings["server"]["network"]["port"] == 7777
    assert _load(save(experiment))[1].tests == experiment.tests


def test_what_was_saved_keeps_its_value_and_its_order(save_both):
    experiment = _experiment(_probe(extra_setting="x", text="b"))
    dump = experiment.model_dump(mode="json")["tests"][0]["services"]["one"]
    del dump["restart_policy"]

    for saved, _ in save_both(experiment):
        assert {key: saved[key] for key in dump} == dump
        assert saved["text"] == "b"
        assert [key for key in saved if key in dump] == list(dump)
        assert list(saved)[-1] == "text"


def test_an_own_setting_of_each_kind_is_saved_as_plain_data(save_both, warned):
    experiment = _experiment(
        _probe(
            text="b",
            unset=None,
            level=Level.LOW,
            folder=Path("/own"),
            names={"b"},
            nested={"a": {"b": 1}},
            anything=Path,
            api_token="own-token",
            spelled=2,
        )
    )

    for saved, comments in save_both(experiment):
        assert {key: saved[key] for key in OWN_NAMES & set(saved)} == {
            "text": "b",
            "unset": None,
            "level": "low",
            "folder": "/own",
            "names": ["b"],
            "nested": {"a": {"b": 1}},
            "anything": str(Path),
            "api_token": "own-token",
            "spelled": 2,
        }
        assert comments == DEFAULTS_COMMENT
    assert not any("left out" in text for text in warned)


def test_an_own_setting_at_its_default_is_in_neither_file(save_both):
    for saved, comments in save_both(_experiment(_probe())):
        assert OWN_NAMES & set(saved) == set()
        assert comments == DEFAULTS_COMMENT


def test_an_own_setting_changed_in_place_is_saved(save_both):
    service = _probe()
    service.names.add("b")
    assert "names" not in service.model_fields_set

    for saved, _ in save_both(_experiment(service)):
        assert sorted(saved["names"]) == ["a", "b"]


def test_an_own_setting_that_cannot_be_compared_with_its_default_is_saved(save_both):
    service = _probe()
    # Not counted as set, as code that writes __dict__ leaves it
    service.__dict__["anything"] = NotComparable()

    for saved, _ in save_both(_experiment(service)):
        assert saved["anything"] == "not comparable"


def test_an_own_setting_whose_default_cannot_be_made_is_saved(save_both):
    service = WithoutDefault(**_service("probe", text="b"))
    service.model_fields_set.remove("text")

    for saved, _ in save_both(_experiment(service)):
        assert saved["text"] == "b"


def test_an_own_setting_with_two_names_is_saved_under_the_first(save_both):
    for saved, _ in save_both(_experiment(_probe(name_b=5))):
        assert OWN_NAMES & set(saved) == {"name_a"}
        assert ProbeConfig(**saved).two_names == 5


def test_a_model_in_an_own_setting_is_saved_by_its_own_class(save_both):
    experiment = _experiment(
        _probe(item=LargeItem(size=2), items={1: LargeItem(colour="blue")})
    )

    for saved, _ in save_both(experiment):
        assert saved["item"] == {"size": 2}
        assert saved["items"] in ({1: {"colour": "blue"}}, {"1": {"colour": "blue"}})


def test_an_execution_environments_own_setting_is_saved(save, save_test):
    experiment = _experiment(
        _probe(), execution_environment=[ProbeEnvironment(type="probe", depth=4)]
    )

    data = yaml.safe_load(save(experiment).read_text(encoding="utf-8"))
    test_data = yaml.safe_load(
        save_test(experiment.tests[0]).read_text(encoding="utf-8")
    )

    assert data["tests"][0]["execution_environment"][0]["depth"] == 4
    assert test_data["tests"][0]["execution_environment"][0]["depth"] == 4


NOT_DATA = "it cannot be written as data"
HIDDEN = "its type hides its text"


@pytest.mark.parametrize(
    ("settings", "name", "reason"),
    [
        ({"raw": b"\xfe"}, "raw", NOT_DATA),
        ({"anything": WithoutText()}, "anything", NOT_DATA),
        ({"anything": HOLDS_ITSELF}, "anything", NOT_DATA),
        ({"anything": float("inf")}, "anything", NOT_DATA),
        ({"anything": float("nan")}, "anything", NOT_DATA),
        ({"nested": {"a": [1, float("inf")]}}, "nested", NOT_DATA),
        ({"anything": {1: "a", "1": "b"}}, "anything", NOT_DATA),
        ({"loose": {"more": float("inf")}}, "loose.more", NOT_DATA),
        ({"hidden": "own-secret"}, "hidden", HIDDEN),
        ({"anything": [SecretStr("x")]}, "anything", HIDDEN),
        ({"anything": Holder(SecretStr("x"))}, "anything", HIDDEN),
        ({"anything": Holder(Item(hidden="x"))}, "anything.inner.hidden", HIDDEN),
        ({"anything": {"a\nb": Item(hidden="x")}}, "anything.a\nb.hidden", HIDDEN),
        ({"item": {"hidden": "x"}}, "item.hidden", HIDDEN),
        ({"loose": {"more": SecretStr("x")}}, "loose.more", HIDDEN),
        ({"loose": {"more": Item(hidden="x")}}, "loose.more.hidden", HIDDEN),
        ({"excluded": "own"}, "excluded", "its class keeps it out of dumps"),
        ({"numbers": [5]}, "from_a_list", "a load reads it from inside another one"),
    ],
)
def test_an_own_setting_no_file_can_hold_is_named_in_both_and_in_a_warning(
    save_both, warned, settings, name, reason
):
    both = save_both(_experiment(_probe(text="b", **settings)))
    # A line break in a key is shown, not written
    shown = repr(name)[1:-1]

    for saved, comments in both:
        assert saved["text"] == "b"
        assert not _holds(saved, name)
        assert "**" not in str(saved)
        assert comments == [
            "# Settings of a plugin that are not in this file:",
            f"#   'tests[0].services.one.{shown}': {reason}",
            *DEFAULTS_COMMENT,
        ]
    named = [text for text in warned if shown in text and reason in text]
    assert ["experiment_config.yaml" in text for text in named] == [True, False]
    assert ["test_config.yaml" in text for text in named] == [False, True]


def test_an_own_setting_that_its_classs_dump_lacks_does_not_stop_the_run(save_both):
    service = DropsItsSetting(**_service("probe", text="b"))

    for saved, comments in save_both(_experiment(service)):
        assert "text" not in saved
        assert "one.text': it cannot be written as data" in "\n".join(comments)


def test_a_null_that_the_type_refuses_is_left_out_and_named(save_both):
    service = _probe(anything=None, unset=None)
    # Past the validation of an assignment, as code that writes __dict__ does
    service.__dict__["text"] = None

    for saved, comments in save_both(_experiment(service)):
        assert OWN_NAMES & set(saved) == {"anything", "unset"}
        assert "one.text': it is null, which its type refuses" in "\n".join(comments)
        assert len(comments) == 2 + len(DEFAULTS_COMMENT)


def test_a_setting_left_out_of_the_global_configuration_is_named_too(save, save_test):
    experiment = _experiment(_probe())
    global_config = GlobalConfig(paths=ProbePaths(hidden="x"))

    for path in (save(experiment, global_config), save_test(experiment.tests[0])):
        text = path.read_text(encoding="utf-8")
        assert "#   'paths.hidden': its type hides its text\n" in text


def test_text_omegaconf_refuses_leaves_out_that_one_setting(save, save_test, warned):
    first = _test(_probe(text="a ${ b", api_token="kept"))
    second = _test(_probe(text="b"), name="u")

    path = save(ExperimentConfig(tests=[first, second]))
    text = path.read_text(encoding="utf-8")
    services = [test["services"]["one"] for test in yaml.safe_load(text)["tests"]]

    assert OWN_NAMES & set(services[0]) == {"api_token"}
    assert services[1]["text"] == "b"
    named = "'tests[0].services.one.text': OmegaConf cannot read a '${' in it"
    assert f"#   {named}\n" in text
    assert len([line for line in warned if "services.one.text" in line]) == 1
    # yaml.dump writes test_config.yaml, and takes any text
    test_data = yaml.safe_load(save_test(first).read_text(encoding="utf-8"))
    assert test_data["tests"][0]["services"]["one"]["text"] == "a ${ b"


def test_control_a_version_named_in_a_saved_file_brings_its_own_settings(loaded, save):
    """Holds without the step for own settings too: it must not write the version."""
    service = _service("picoquic")
    service["protocol"]["version"] = "rfc9000"
    path = save(loaded(one=service))
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["tests"][0]["services"]["one"]["protocol"]["version"] = "draft29"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    service["protocol"]["version"] = "draft29"

    assert _load(path)[1].tests == loaded(one=service).tests

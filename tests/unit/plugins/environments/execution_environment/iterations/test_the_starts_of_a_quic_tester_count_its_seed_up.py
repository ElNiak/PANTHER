"""Each start of a QUIC tester under iterations draws from a seed of its own.

The iterations wrapper starts one command several times, and a QUIC tester's
command holds one seed. A tester whose manager asks for it gets the command's
number at its first start and the next numbers at the later ones, so its
iterations differ. Every other service gets the same words at each start.

The managers are built from PANTHER's shipped examples as ``panther run`` builds
them, without Docker. Each wrapper script is written by its own setup step and
run by bash as the entrypoint runs it, with a stand-in for the service's program
that writes down the words it gets.
"""

import copy
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

import panther
from panther.config import ConfigurationManager
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.environments.execution_environment.iterations.config_schema import (
    IterationsConfig,
)
from panther.plugins.environments.execution_environment.iterations.iterations import (
    IterationsEnvironment,
)
from panther.plugins.plugin_manager import PluginManager

PACKAGE = Path(panther.__file__).resolve().parent
IVY_TESTER = PACKAGE / "plugins" / "services" / "testers" / "panther_ivy"
needs_ivy_tester = pytest.mark.skipif(
    not (IVY_TESTER / "config_schema.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)

EXAMPLES = PACKAGE.parent / "experiment-config"
QUIC_EXAMPLE = EXAMPLES / "base/experiment_config_example_minimal.yaml"
QUIC_TEST = "QUIC Server-Client Communication Test"
MINIP_EXAMPLE = (
    EXAMPLES / "protocols/minip/experiment_config_example_minimal_minip.yaml"
)
TIMESTAMP = "ts1"
LARGEST = 2**31 - 1

in_both_modes = pytest.mark.parametrize(
    "parallel", [False, True], ids=["one-after-the-other", "parallel"]
)


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    """Point HOME and Docker away from this machine, with new singletons."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")
    # A DockerBuilder writes these three; set here, they are put back afterwards
    for name in ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE"):
        monkeypatch.setenv(name, "1")
    singletons = (
        PluginManager.reset_singleton,
        DockerBuilder.reset_singleton,
        EventManager.reset_instance,
    )
    for reset in singletons:
        reset()
    yield
    for reset in singletons:
        reset()


def managers(tmp_path, example, name=None, **tester_keys):
    """Return the service managers of one test of a shipped example.

    Args:
        tmp_path: The folder for the configuration and its outputs.
        example: The example's file.
        name: The test's name, or None for the example's first test.
        **tester_keys: Keys written into the Ivy tester's service; the key
            ``test`` names its Ivy test.

    Returns:
        The managers by the name of their implementation.
    """
    config = yaml.safe_load(example.read_text())
    config["paths"] = {"output_dir": str(tmp_path / "outputs")}
    case = next(c for c in config["tests"] if name in (None, c["name"]))
    case = copy.deepcopy(case)
    case.pop("execution_environment", None)
    [tester] = [
        service
        for service in case["services"].values()
        if service["implementation"]["name"] == "panther_ivy"
    ]
    if test := tester_keys.pop("test", None):
        tester["implementation"]["test"] = test
    tester.update(tester_keys)
    config["tests"] = [case]
    file = tmp_path / "experiment.yaml"
    file.write_text(yaml.safe_dump(config))

    global_config, experiment = ConfigurationManager().load_full_config(str(file))
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("iterations-seed-test")
    host.test_config = experiment.tests[0]
    host.test_name = host.test_config.name
    host.services = host.test_config.services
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
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    return {manager.implementation_name: manager for manager in host.service_managers}


def service(**attributes):
    """Return a stand-in manager with the attributes the environment reads."""
    return SimpleNamespace(
        service_name="service",
        role="client",
        run_cmd={},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
        **attributes,
    )


def an_environment(tmp_path, **config):
    """Return an iterations environment, of three iterations unless told."""
    return IterationsEnvironment(
        IterationsConfig(**{"iterations": 3, **config}),
        str(tmp_path / "out"),
        "execution_environment",
        "iterations",
        EventManager(),
    )


def set_up(environment, manager):
    """Let an environment set up one service, and return its setup steps."""
    manager.run_cmd["pre_run_cmds"] = []
    manager.run_cmd["post_run_cmds"] = []
    environment.setup_environment(
        services_managers=[manager],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    return manager.run_cmd["pre_run_cmds"]


class Runs:
    """What the starts of one wrapped service got, and what the wrapper wrote."""

    def __init__(self, tmp_path, manager, words, failing=(None, 0), **config):
        """Run a service's words plainly, then under its wrapper script.

        Args:
            tmp_path: The folder that takes the place of the container's /tmp
                and, in ``logs``, of its /app/logs.
            manager: The service's manager.
            words: The words after the program's name, as bash text.
            failing: A seed, and the exit status of a start that gets it. Every
                other start passes; the wrapper must exit with this status.
            **config: The settings of the iterations environment.
        """
        self.folder = tmp_path
        logs = tmp_path / "logs"
        logs.mkdir()
        self.program = tmp_path / "program.sh"
        self.program.write_text(
            "#!/bin/sh\n"
            "slot=1\n"
            f'until mkdir "{tmp_path}/start$slot" 2>/dev/null; do\n'
            "    slot=$((slot + 1))\n"
            "done\n"
            f'printf "%s\\n" "$@" > "{tmp_path}/start$slot/words"\n'
            f'case " $* " in *" seed={failing[0]} "*) exit {failing[1]};; esac\n'
        )
        self.program.chmod(0o755)
        command = self.on_host(f"{self.program} {words}")

        self.bash(command)
        [self.plain] = self.starts()
        for step in set_up(an_environment(tmp_path, **config), manager):
            self.bash(self.on_host(step))
        wrapper = logs / f"{manager.service_name}_exec_env_wrappers.txt"
        self.bash(wrapper.read_text().strip().replace('"$@"', command), failing[1])
        self.wrapped = self.starts()[1:]
        name = f"{manager.service_name}_iterations"
        log = (logs / f"{name}_{TIMESTAMP}.log").read_text()
        self.logged = [
            line for line in log.splitlines() if line.startswith("Executing command:")
        ]
        summary = logs / f"{name}_summary_{TIMESTAMP}.txt"
        self.summary = summary.read_text() if summary.exists() else None

    def on_host(self, text):
        """Point the container's folders in a command into this run's folder."""
        # The program already stands in this folder, which may be below /tmp
        parts = text.split(str(self.folder))
        parts = [
            part.replace("/tmp/", f"{self.folder}/").replace(
                "/app/logs", f"{self.folder}/logs"
            )
            for part in parts
        ]
        return str(self.folder).join(parts)

    def bash(self, text, status=0):
        """Run one command text as the entrypoint does, and check its exit status."""
        run = subprocess.run(["bash", "-c", text], capture_output=True, text=True)
        assert run.returncode == status, run.stderr

    def starts(self):
        """Return the words of each start, in the order they started."""
        files = [
            self.folder / f"start{number}" / "words"
            for number in range(1, len(list(self.folder.glob("start*"))) + 1)
        ]
        return [file.read_text().splitlines() for file in files]


def run_of(tmp_path, manager, **config):
    """Run a real manager's own command under its wrapper script."""
    words = manager.run_cmd["run_cmd"]["command_args"]
    return Runs(tmp_path, manager, words, **config)


def seeds(words):
    """Return the number of every ``seed=`` word."""
    return [int(word[5:]) for word in words if word.startswith("seed=")]


def with_seed(words, seed):
    """Return the words with every ``seed=`` word set to one number."""
    return [f"seed={seed}" if word.startswith("seed=") else word for word in words]


@needs_ivy_tester
@in_both_modes
@pytest.mark.parametrize("seed", [0, 41], ids=["picked", "set"])
def test_each_start_of_a_quic_tester_gets_the_next_seed(tmp_path, seed, parallel):
    parameters = {"parameters": {"seed": seed}}
    tester = managers(tmp_path, QUIC_EXAMPLE, QUIC_TEST, version=parameters)
    runs = run_of(tmp_path, tester["panther_ivy"], parallel=parallel)

    [first] = seeds(runs.plain)
    assert first == seed or (seed == 0 and first >= 1)
    # A picked number may be the largest one, which 1 follows
    following = [(first + more - 1) % LARGEST + 1 for more in (0, 1, 2)]
    # Parallel starts may reach the stand-in in any order
    expected = [with_seed(runs.plain, number) for number in following]
    assert sorted(runs.wrapped) == sorted(expected)
    if not parallel:
        assert runs.wrapped == expected
    assert runs.logged == [
        f"Executing command: {' '.join([str(runs.program), *words])}"
        for words in expected
    ]


@needs_ivy_tester
@in_both_modes
def test_both_connections_of_an_early_data_test_keep_one_seed(tmp_path, parallel):
    tester = managers(
        tmp_path,
        QUIC_EXAMPLE,
        QUIC_TEST,
        test="quic_server_test_0rtt",
        version={"parameters": {"seed": 41}},
    )["panther_ivy"]
    runs = run_of(tmp_path, tester, parallel=parallel)

    assert seeds(runs.plain) == [41, 41]
    assert sorted(runs.wrapped) == [
        with_seed(runs.plain, number) for number in (41, 42, 43)
    ]


@needs_ivy_tester
@in_both_modes
@pytest.mark.parametrize(
    ("example", "name", "implementation"),
    [
        pytest.param(MINIP_EXAMPLE, None, "panther_ivy", id="minip-tester"),
        pytest.param(QUIC_EXAMPLE, QUIC_TEST, "picoquic", id="picoquic"),
    ],
)
def test_every_start_of_another_service_gets_the_same_words(
    tmp_path, example, name, implementation, parallel
):
    manager = managers(tmp_path, example, name)[implementation]
    runs = run_of(tmp_path, manager, parallel=parallel)

    assert runs.plain != []
    assert runs.wrapped == [runs.plain] * 3
    line = f"Executing command: {' '.join([str(runs.program), *runs.plain])}"
    assert runs.logged == [line] * 3


@in_both_modes
@pytest.mark.parametrize(
    "attributes",
    # Only a real True asks: a stand-in's attribute may be any object
    [
        {},
        {"seed_counts_up_per_start": False},
        {"seed_counts_up_per_start": "yes"},
        {"seed_counts_up_per_start": MagicMock()},
    ],
    ids=["none", "false", "text", "mock"],
)
def test_a_manager_that_does_not_ask_keeps_its_seed(tmp_path, attributes, parallel):
    runs = Runs(tmp_path, service(**attributes), "seed=5", parallel=parallel)

    assert runs.wrapped == [["seed=5"]] * 3


@in_both_modes
def test_only_a_seed_of_digits_changes_and_other_words_stay_whole(tmp_path, parallel):
    words = [
        "'two  blanks'",
        "''",
        '"it\'s"',
        "'a \"quote\"'",
        "'*'",
        "'$HOME'",
        "'back\\slash'",
        "myseed=5",
        "seed",
        "seed=",
        "seed=abc",
        "seed=5x",
        "seed=-5",
        "'seed=5 6'",
        "--seed=5",
        "seed=5",
        "--",
        "seed=0",
        "seed=010",
    ]
    manager = service(seed_counts_up_per_start=True)
    runs = Runs(tmp_path, manager, " ".join(words), parallel=parallel)

    untouched = runs.plain[:15]
    assert untouched[:3] == ["two  blanks", "", "it's"]
    # 010 is ten: a leading 0 does not make a number octal
    assert sorted(runs.wrapped) == sorted(
        [
            [*untouched, "seed=5", "--", "seed=0", "seed=010"],
            [*untouched, "seed=6", "--", "seed=1", "seed=11"],
            [*untouched, "seed=7", "--", "seed=2", "seed=12"],
        ]
    )


@pytest.mark.parametrize(
    ("seed", "following"),
    [
        (LARGEST - 2, [LARGEST - 1, LARGEST]),
        (LARGEST - 1, [LARGEST, 1]),
        (LARGEST, [1, 2]),
        # A number that is set reaches the first start as it is, too large or not
        (LARGEST + 1, [2, 3]),
    ],
)
def test_the_number_after_the_largest_seed_is_1(tmp_path, seed, following):
    manager = service(seed_counts_up_per_start=True)
    runs = Runs(tmp_path, manager, f"seed={seed}")

    assert [seeds(words) for words in runs.wrapped] == [[n] for n in (seed, *following)]


@pytest.mark.parametrize("digits", [19, 20, 40])
def test_a_number_too_long_for_the_shell_still_gives_seeds_in_range(tmp_path, digits):
    manager = service(seed_counts_up_per_start=True)
    runs = Runs(tmp_path, manager, f"seed={'9' * digits}")

    [[first], [second], [third]] = [seeds(words) for words in runs.wrapped]
    assert first == int("9" * digits)
    assert 1 <= second <= LARGEST and 1 <= third <= LARGEST
    assert third == second % LARGEST + 1


@in_both_modes
def test_the_summary_counts_the_starts_of_a_counted_up_seed(tmp_path, parallel):
    manager = service(seed_counts_up_per_start=True)
    runs = Runs(tmp_path, manager, "seed=5", parallel=parallel)

    summary = runs.summary.splitlines()
    assert {"runs: 3", "failures: 0", "configured: 3", "started: 3"} <= set(summary)
    assert not any(line.startswith("cut_short") for line in summary)


@in_both_modes
def test_each_of_five_starts_counts_up_without_a_summary(tmp_path, parallel):
    manager = service(seed_counts_up_per_start=True)
    settings = {
        "iterations": 5,
        "aggregate_results": False,
        "parallel": parallel,
    }
    runs = Runs(tmp_path, manager, "seed=5", **settings)

    assert runs.summary is None
    assert sorted(runs.wrapped) == [[f"seed={n}"] for n in range(5, 10)]


@in_both_modes
def test_a_failing_start_of_a_counted_up_seed_fails_the_run(tmp_path, parallel):
    """The second start fails: the wrapper exits with its status, 7."""
    manager = service(seed_counts_up_per_start=True)
    runs = Runs(tmp_path, manager, "seed=5", failing=(6, 7), parallel=parallel)

    assert sorted(runs.wrapped) == [["seed=5"], ["seed=6"], ["seed=7"]]
    assert {"runs: 3", "failures: 1"} <= set(runs.summary.splitlines())


@in_both_modes
def test_the_step_that_counts_up_adds_no_semicolon(tmp_path, parallel):
    """The command builder warns about a command with more than five of them."""
    counts = [
        "\n".join(set_up(an_environment(tmp_path, parallel=parallel), manager)).count(
            ";"
        )
        for manager in (service(), service(seed_counts_up_per_start=True))
    ]

    assert counts[0] == counts[1]


def test_the_setup_says_which_words_count_up(tmp_path):
    """The line promises no more than the wrapper does: a command may hold none."""
    messages = []
    handler = logging.Handler()
    handler.emit = lambda record: messages.append(record.getMessage())

    def said(manager):
        """Return what a setup logs about seeds."""
        messages.clear()
        environment = an_environment(tmp_path)
        logger = environment.logger
        level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            set_up(environment, manager)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(level)
        # Other messages show the script, whose text speaks of a seed too
        return [
            message
            for message in messages
            if message.startswith("Service '") and "seed" in message
        ]

    [message] = said(service(seed_counts_up_per_start=True))
    assert "'service'" in message
    assert "each seed=<number> word of its command counts up by one" in message
    assert said(service()) == []

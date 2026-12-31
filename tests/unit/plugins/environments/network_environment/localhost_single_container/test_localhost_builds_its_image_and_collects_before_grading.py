"""A Localhost test starts an image of its own and is graded on its outputs.

The image holds the test's compiled files, so each test builds it, whether or
not the configuration forces the images' build. The outputs leave the container
before the grading, which comes before the teardown. Docker is stood in.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.plugins.environments.network_environment.localhost_single_container import (
    localhost_single_container,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)

START = "=== Starting RUNTIME phase ===\n"


def start(
    stand_in,
    tmp_path,
    daemon,
    services,
    force=False,
    prepare=None,
    handler=logging.NullHandler(),
):
    """Set a Localhost test up and start its container.

    Returns:
        What load_test returns, with the environment.
    """
    loaded = stand_in.load_test(
        tmp_path, "localhost_single_container", services, force, prepare
    )
    daemon.images.update(stand_in.service_images(loaded))
    env = localhost_single_container.LocalhostSingleContainerEnvironment(
        LocalhostSingleContainerConfig(),
        str(loaded.out),
        "network_environment",
        "localhost_single_container",
        loaded.events,
    )
    env.initialize(
        loaded.test, str(loaded.out), loaded.events, loaded.setup["global_config"]
    )
    env.logger.addHandler(handler)
    try:
        with stand_in.standing_in(daemon, localhost_single_container):
            assert env.setup_environment(**loaded.setup)
            env.run()
    finally:
        env.logger.removeHandler(handler)
    loaded.env = env
    return loaded


@pytest.mark.parametrize("force", [False, True], ids=["reuse", "force"])
def test_each_test_builds_and_starts_its_own_image(stand_in, tmp_path, force):
    """A value changed between two tests is in the second one's image."""
    daemon = stand_in.LocalhostDocker()
    for number, value in enumerate(("first-value", "second-value"), 1):
        folder = tmp_path / value
        folder.mkdir()

        loaded = start(
            stand_in,
            folder,
            daemon,
            "picoquic-pair",
            force,
            lambda managers: managers["server"].environments.update(GIVEN=value),
        )

        image = daemon.container["image"]
        # Recording needs no right that Docker does not give every container
        started = [words for words in daemon.commands if words[1] == "run"][-1]
        assert not [word for word in started if word.startswith("--cap")]
        assert daemon.verbs().count("build") == number
        assert f'export GIVEN="{value}"' in daemon.dockerfiles[image]
        with stand_in.standing_in(daemon, localhost_single_container):
            loaded.env.teardown_environment()
        assert daemon.container is None
        assert image not in daemon.images


def test_the_container_has_a_network_of_its_own_and_publishes_no_port(
    stand_in, tmp_path, caplog
):
    """Its lo is not the computer's, and a busy port does not stop the test."""
    daemon = stand_in.LocalhostDocker()
    ports = {"server": ["4443:4443/udp", "5000:5000"], "client": []}

    start(
        stand_in,
        tmp_path,
        daemon,
        "picoquic-pair",
        force=True,
        prepare=lambda managers: [
            setattr(manager, "ports", ports[name]) for name, manager in managers.items()
        ],
        handler=caplog.handler,
    )

    (started,) = [words for words in daemon.commands if words[1] == "run"]
    options = started[: started.index(daemon.container["image"])]
    given = [word for word in options if word.startswith("-")]
    assert set(given) == {"-d", "--name", "--label", "-v"}
    (line,) = [x for x in caplog.records if "publishes no port" in x.getMessage()]
    assert line.getMessage().endswith(": server (4443:4443/udp, 5000:5000)")
    assert line.levelno == logging.INFO, "PANTHER fills in ports by itself"


@pytest.mark.parametrize(
    ("printed", "passed"),
    [
        ("< quic.packet\ntest_completed\n", True),
        ("< quic.packet\nassumption_failed(quic.ivy: line 3)\ntest_completed\n", False),
    ],
    ids=["completed", "violation"],
)
def test_an_ivy_pair_is_graded_on_what_the_container_holds(
    stand_in, tmp_path, printed, passed
):
    """The outputs are read out once the wait is over, and once more at the end."""
    daemon = stand_in.LocalhostDocker()
    loaded = start(stand_in, tmp_path, daemon, "ivy-pair", force=True)
    daemon.files = {
        "ivy_client/stdout.log": START + printed,
        "ivy_client/stderr.log": START,
        "server/runtime/stdout.log": START,
        "server/runtime/stderr.log": START,
    }
    analyzer = OutputAnalyzer(
        SimpleNamespace(
            logger=logging.getLogger("localhost-grading-test"),
            emitter_registry=MagicMock(),
            test_name="localhost",
            test_experiment_dir=loaded.out,
            environment_plugin_manager=[loaded.env],
            service_managers=list(loaded.managers.values()),
        )
    )

    with stand_in.standing_in(daemon, localhost_single_container):
        graded = analyzer.run_tester_analysis(analyzer.collect_outputs())
        loaded.env.teardown_environment()

    assert graded["ivy_client"]["results"]["passed"] is passed
    verbs = daemon.verbs()
    assert verbs.count("cp") == 2
    assert "cp" not in verbs[verbs.index("rm") :], "the container is gone by then"


def test_each_empty_capture_is_one_warning(stand_in, tmp_path):
    """The outputs are collected before the grading and again at the end."""
    daemon = stand_in.LocalhostDocker()
    env = start(stand_in, tmp_path, daemon, "picoquic-pair").env
    names = ("server", "client")
    daemon.files = {f"{name}/artifacts/{name}.pcap": "" for name in names}

    with (
        stand_in.standing_in(daemon, localhost_single_container),
        patch.object(env.logger, "warning") as warning,
    ):
        outputs = [env.collect_outputs(), env.collect_outputs()]
        env.teardown_environment()

    said = [call.args[0] % call.args[1:] for call in warning.call_args_list]
    empty = [text for text in said if "No packets of" in text]
    assert [text.split()[3] for text in empty] == list(names)
    assert all({f"pcap_{name}" for name in names} <= set(x) for x in outputs)


def test_a_second_launch_collects_its_own_outputs(stand_in, tmp_path):
    """What the first container gave is not taken for the second one's."""
    daemon = stand_in.LocalhostDocker()
    loaded = start(stand_in, tmp_path, daemon, "server", force=True)
    env = loaded.env

    with stand_in.standing_in(daemon, localhost_single_container):
        env.collect_outputs()
        env.teardown_environment()
        assert daemon.container is None
        assert env.setup_environment(**loaded.setup)
        env.launch_environment_services()
        env.collect_outputs()

    verbs = daemon.verbs()
    assert verbs.count("run") == 2
    last = len(verbs) - verbs[::-1].index("run")
    assert verbs[last:].count("cp") == 1

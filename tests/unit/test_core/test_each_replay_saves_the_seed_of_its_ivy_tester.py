"""A replay's ``test_config.yaml`` repeats the random draws of its Ivy tester.

A repeated test gives its Ivy tester another seed in each replay. The seed must
be in the replay's own configuration before the run saves it: chosen later, when
the tester's command is made, it would be in the log alone. The files here are
saved by a real manager's dry run and loaded as a user's file is.
"""

import pytest
import yaml

from panther.config import ConfigurationManager

pytest.importorskip(
    "panther.plugins.services.testers.panther_ivy.panther_ivy",
    reason="panther_ivy submodule not available",
)

# Each protocol's version, its Ivy test, the program it tests and that one's version
PROTOCOLS = {
    "quic": ("rfc9000", "quic_server_test_stream", "picoquic", "rfc9000"),
    "minip": ("functional", "ping_server_test", "ping_pong", "functional"),
    "bgp": ("rfc4271", "bgp_test_open", "frr_bgp", "rfc4271"),
}


def _test(protocol, iterations, seed=None):
    """Return a test whose client is an Ivy tester."""
    version, ivy_test, program, its_version = PROTOCOLS[protocol]
    tester = {
        "implementation": {"name": "panther_ivy", "type": "testers", "test": ivy_test},
        "protocol": {
            "name": protocol,
            "version": version,
            "role": "client",
            "target": "server",
        },
    }
    if seed is not None:
        tester["version"] = {"parameters": {"seed": seed}}
    return {
        "name": "Often",
        "iterations": iterations,
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": {
                "implementation": {"name": program, "type": "iut"},
                "protocol": {
                    "name": protocol,
                    "version": its_version,
                    "role": "server",
                },
            },
            "ivy": tester,
        },
    }


def _load(path):
    return ConfigurationManager().load_full_config(str(path))


def _seed(test):
    """Return the seed that the tester's command reads, or None."""
    settings = test.services["ivy"].implementation.version_config or {}
    seed = settings.get("parameters", {}).get("seed")
    return seed.get("value") if isinstance(seed, dict) else seed


def _services(tests):
    """Return every setting of each test's services, their plugin's own included."""
    return [
        {name: service.model_dump() for name, service in test.services.items()}
        for test in tests
    ]


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """Run with a fresh HOME and a DOCKER_HOST nothing listens on."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def ran(real_experiment_manager, no_handler_left, tmp_path):
    """Return a function that runs one test dry.

    It gives the configuration of each test case, and what its file loads as.
    """
    manager = real_experiment_manager

    def _ran(test):
        path = tmp_path / "given.yaml"
        output = {"output_dir": str(tmp_path / "outputs")}
        # In the test's own order: the tester comes after a service without a seed
        config = {"paths": output, "tests": [test]}
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        manager.global_config, experiment = _load(path)
        manager.initialize_experiments(experiment)
        assert manager.run_tests() is True
        files = [
            case.test_experiment_dir / "test_config.yaml" for case in manager.test_cases
        ]
        return [case.test_config for case in manager.test_cases], [
            _load(file)[1].tests[0] for file in files
        ]

    yield _ran
    manager.cleanup()


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("seed", [41, "41"])
def test_a_seed_that_is_set_counts_up_and_is_saved(ran, protocol, seed):
    replays, saved = ran(_test(protocol, 3, seed))

    assert [str(_seed(replay)) for replay in replays] == ["41", "42", "43"]
    assert _services(saved) == _services(replays)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_without_a_seed_each_replay_saves_a_number_of_its_own(ran, protocol):
    replays, saved = ran(_test(protocol, 3))
    seeds = [_seed(replay) for replay in replays]

    assert len(set(seeds)) == 3
    assert all(1 <= seed <= 2**31 - 1 for seed in seeds)
    assert _services(saved) == _services(replays)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_test_that_runs_once_keeps_what_its_file_says(ran, protocol):
    [only], [saved] = ran(_test(protocol, 1))

    assert only.services["ivy"].implementation.version_config is None
    assert _services([saved]) == _services([only])

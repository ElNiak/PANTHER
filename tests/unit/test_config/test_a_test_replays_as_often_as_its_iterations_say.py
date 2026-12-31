"""A test's ``iterations`` is the number of times the whole test is run.

``TestConfig.replays`` gives one configuration per run. A test that runs once
gives itself. The name of a replay ends in its number, padded so that names
sort in the order they run, and no configured test may have such a name.
"""

import pytest

from panther.config.core.models.experiment import ExperimentConfig, TestConfig
from panther.config.core.models.service import ServiceConfig

# The longest name with a folder for each of its 10 replays: 255 characters less
# those of "0_", the test's place in the file, and those of " replay 01 of 10"
LONGEST = 255 - 2 - 16


def _test(name="Handshake", iterations=1):
    """Return the settings of a test with one service."""
    return {
        "name": name,
        "iterations": iterations,
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
            }
        },
    }


def test_a_test_that_runs_once_is_its_only_replay():
    """The very object is handed back, under its own name."""
    test = TestConfig(**_test())

    replays = test.replays()

    assert len(replays) == 1
    assert replays[0] is test
    assert test.name == "Handshake"


def test_each_replay_has_a_name_and_runs_once():
    """The configuration of a replay describes one run, and is not replayed."""
    replays = TestConfig(**_test(iterations=3)).replays()

    assert [replay.name for replay in replays] == [
        "Handshake replay 1 of 3",
        "Handshake replay 2 of 3",
        "Handshake replay 3 of 3",
    ]
    assert [replay.iterations for replay in replays] == [1, 1, 1]


@pytest.mark.parametrize(
    ("iterations", "first", "last"),
    [
        (9, "Handshake replay 1 of 9", "Handshake replay 9 of 9"),
        (10, "Handshake replay 01 of 10", "Handshake replay 10 of 10"),
        (1000, "Handshake replay 0001 of 1000", "Handshake replay 1000 of 1000"),
    ],
)
def test_the_names_sort_in_the_order_the_replays_run(iterations, first, last):
    names = [r.name for r in TestConfig(**_test(iterations=iterations)).replays()]

    assert (names[0], names[-1]) == (first, last)
    assert len(names) == iterations
    assert names == sorted(names)


def test_a_replay_shares_no_setting_with_another():
    """Loading a plugin writes into a service's settings."""
    test = TestConfig(**_test(iterations=2))
    first, second = test.replays()

    first.services["server"].implementation.name = "changed"
    first.steps.wait = 1234

    assert second.services["server"].implementation.name == "picoquic"
    assert test.services["server"].implementation.name == "picoquic"
    assert second.steps.wait != 1234
    assert test.iterations == 2


class DrawingService(ServiceConfig):
    """A service whose program draws from a seed of its own in each replay."""

    seed: int = 40

    def prepare_replay(self, number):
        """Count the seed up."""
        self.seed += number


def test_each_replays_services_prepare_themselves_for_it():
    """The configured test keeps what its file says."""
    test = TestConfig(**_test(iterations=3))
    plain = test.services["server"]
    test.services = {"first": plain, "second": DrawingService(**plain.to_dict())}

    replays = test.replays()

    assert [replay.services["second"].seed for replay in replays] == [41, 42, 43]
    assert [replay.services["first"] for replay in replays] == [plain] * 3
    assert test.services["second"].seed == 40


def test_the_service_of_a_test_that_runs_once_is_not_prepared():
    test = TestConfig(**_test())
    plain = test.services["server"]
    test.services = {"server": DrawingService(**plain.to_dict())}

    assert test.replays()[0].services["server"].seed == 40


def test_a_replay_is_told_from_a_test_with_such_a_name():
    first, _ = TestConfig(**_test(iterations=2)).replays()
    named = TestConfig(**_test("Handshake replay 1 of 2"))

    assert first.name == named.name
    assert first.replay_ending == " replay 1 of 2"
    assert named.replay_ending == ""
    assert first.to_dict() == named.to_dict()


def test_a_name_too_long_for_a_replays_folder_is_refused():
    name = "x" * (LONGEST + 1)
    with pytest.raises(ValueError, match="Test name too long to replay") as refusal:
        ExperimentConfig(tests=[_test(name, 10)])

    assert f"'{name}'" in str(refusal.value)
    assert "a folder name of 256 bytes" in str(refusal.value)
    assert "at most 255 fit; shorten the test's name by 1" in str(refusal.value)


def test_the_place_in_the_file_counts_as_part_of_the_folders_name():
    """The eleventh test's folder starts with "10_", one character more."""
    others = [_test(f"Other {number}") for number in range(10)]
    name = "x" * LONGEST

    assert ExperimentConfig(tests=[_test(name, 10), *others])
    with pytest.raises(ValueError, match="Test name too long to replay"):
        ExperimentConfig(tests=[*others, _test(name, 10)])


def test_a_long_name_of_a_test_that_runs_once_is_not_refused():
    """It is as it was: the folder fails when it is made."""
    assert ExperimentConfig(tests=[_test("x" * 300)])


def test_a_test_may_not_have_the_name_of_anothers_replay():
    """Both would write their events and times under one name."""
    with pytest.raises(ValueError, match="Test names must be unique") as refusal:
        ExperimentConfig(tests=[_test(iterations=3), _test("Handshake replay 2 of 3")])

    assert "'Handshake replay 2 of 3'" in str(refusal.value)
    assert "'Handshake'" in str(refusal.value)


def test_the_refusal_holds_whichever_test_comes_first():
    with pytest.raises(ValueError, match="Test names must be unique"):
        ExperimentConfig(tests=[_test("Handshake replay 2 of 3"), _test(iterations=3)])


@pytest.mark.parametrize(
    "other", ["Handshake replay 4 of 3", "Handshake replay 1 of 4"]
)
def test_a_name_no_replay_takes_is_allowed(other):
    config = ExperimentConfig(tests=[_test(iterations=3), _test(other)])

    assert [test.name for test in config.tests] == ["Handshake", other]


def test_a_name_like_a_replays_is_allowed_beside_a_test_that_runs_once():
    config = ExperimentConfig(tests=[_test(), _test("Handshake replay 1 of 1")])

    assert len(config.tests) == 2

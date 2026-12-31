"""The MiniP example names Ivy tests that exist and lets each of them end.

A whole MiniP test with the Ivy tester takes about two minutes against the
ping_pong program that follows the rules: 120 to 127 seconds in native runs. A
shorter timeout of the tester ends the test without a verdict, and a shorter one
of ping_pong takes the tester's partner away. The test's wait counts from the
deployment, so it covers the tester's compile as well.
"""

from pathlib import Path

import pytest
import yaml

import panther

ROOT = Path(panther.__file__).resolve().parents[1]
EXAMPLE = (
    ROOT / "experiment-config/protocols/minip"
    "/experiment_config_example_minimal_minip.yaml"
)
MODEL = (
    ROOT / "panther/plugins/services/testers/panther_ivy/protocol-testing/minip"
    "/minip_tests"
)

#: About twice the longest whole run seen: a slower machine needs more.
WHOLE_RUN_SECONDS = 250
#: For the tester's compile: the least that the shipped Docker Compose tests
#: under base/ and protocols/ leave a tester that sets its timeout.
COMPILE_SECONDS = 300

TESTS = yaml.safe_load(EXAMPLE.read_text())["tests"]


def tester_and_program(test):
    """Return the Ivy tester's service and the tested program's."""
    services = test["services"].values()
    [tester] = [s for s in services if s["implementation"]["name"] == "panther_ivy"]
    [program] = [s for s in services if s is not tester]
    return tester, program


def test_the_example_tests_a_client_and_a_server():
    """One test for each role of the tester."""
    roles = [tester_and_program(test)[0]["protocol"]["role"] for test in TESTS]

    assert roles == ["server", "client"]


@pytest.mark.skipif(
    not MODEL.is_dir(), reason="the panther_ivy submodule is not checked out"
)
@pytest.mark.parametrize("test", TESTS, ids=lambda test: test["name"])
def test_the_ivy_test_exists_for_the_programs_role(test):
    """The model keeps the tests of a client apart from those of a server."""
    tester, program = tester_and_program(test)
    folder = MODEL / f"{program['protocol']['role']}_tests"

    assert (folder / f"{tester['implementation']['test']}.ivy").is_file()


@pytest.mark.parametrize("test", TESTS, ids=lambda test: test["name"])
def test_a_whole_run_and_the_compile_fit_the_limits(test):
    """Both services last for a whole run, and the wait for the compile too."""
    tester, program = tester_and_program(test)

    assert tester["timeout"] >= WHOLE_RUN_SECONDS
    assert program["timeout"] >= tester["timeout"]
    assert test["steps"]["wait"] >= tester["timeout"] + COMPILE_SECONDS

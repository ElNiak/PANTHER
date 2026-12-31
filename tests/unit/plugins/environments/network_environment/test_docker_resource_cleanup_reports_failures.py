"""Docker resource cleanup reports a resource kind it cannot clean, and goes on.

A docker command that does not end in time is such a failure. The result keeps the
kinds that failed when it is copied, compared or shown.
"""

import logging
import subprocess
from types import SimpleNamespace

import pytest

from panther.plugins.environments.network_environment import utils
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
    RemovedResourceCounts,
)

PREFIX = "panther_cleanup_case"


class Capture(logging.Handler):
    """Keeps every record its logger writes."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def warnings_logged():
    """The records the cleanup module's logger writes (PANTHER's do not propagate)."""
    module_logger = logging.getLogger(utils.__name__)
    capture = Capture()
    module_logger.addHandler(capture)
    level = module_logger.level
    module_logger.setLevel(logging.DEBUG)
    try:
        yield capture.records
    finally:
        module_logger.removeHandler(capture)
        module_logger.setLevel(level)


def warning_lines(records):
    return [r.getMessage() for r in records if r.levelno == logging.WARNING]


def test_no_docker_binary_is_reported_for_each_resource_kind(
    tmp_path, monkeypatch, warnings_logged
):
    monkeypatch.setenv("PATH", str(tmp_path))

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed == {"containers": 0, "images": 0, "volumes": 0, "networks": 0}
    lines = warning_lines(warnings_logged)
    assert len(lines) == 4
    for kind, line in zip(("containers", "images", "volumes", "networks"), lines):
        assert f"Docker {kind}" in line
        assert PREFIX in line


def _is_listing(cmd):
    return cmd[1] == "images" or cmd[1] == "ps" or cmd[2] == "ls"


def test_a_kind_that_fails_does_not_stop_the_others(monkeypatch, warnings_logged):
    def run(cmd, capture_output=False, text=False, timeout=None):
        if cmd[:2] == ["docker", "ps"]:
            raise OSError("docker daemon unreachable")
        return SimpleNamespace(
            returncode=0, stdout="id1\n" if _is_listing(cmd) else "", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed == {"containers": 0, "images": 1, "volumes": 1, "networks": 1}
    lines = warning_lines(warnings_logged)
    assert len(lines) == 1
    assert "Docker containers" in lines[0]
    assert PREFIX in lines[0]
    assert "docker daemon unreachable" in lines[0]


def test_an_unreachable_daemon_is_reported_for_each_resource_kind(
    monkeypatch, warnings_logged
):
    # docker reports an unreachable daemon with an exit status, not an exception.
    def run(cmd, capture_output=False, text=False, timeout=None):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Cannot connect to the Docker daemon at unix:///none.sock.\n"
            "Is the docker daemon running?\n",
        )

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed == {"containers": 0, "images": 0, "volumes": 0, "networks": 0}
    lines = warning_lines(warnings_logged)
    assert len(lines) == 4
    for kind, line in zip(("containers", "images", "volumes", "networks"), lines):
        assert f"list Docker {kind}" in line
        assert PREFIX in line
        assert "Cannot connect to the Docker daemon" in line
        assert "Is the docker daemon running" not in line


def test_a_refused_removal_is_reported_and_not_counted(monkeypatch, warnings_logged):
    def run(cmd, capture_output=False, text=False, timeout=None):
        if _is_listing(cmd):
            return SimpleNamespace(returncode=0, stdout="id1\nid2\n", stderr="")
        return SimpleNamespace(
            returncode=1, stdout="", stderr="Error response from daemon: conflict\n"
        )

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed == {"containers": 0, "images": 0, "volumes": 0, "networks": 0}
    lines = warning_lines(warnings_logged)
    assert len(lines) == 4
    for kind, line in zip(("containers", "images", "volumes", "networks"), lines):
        assert f"remove Docker {kind}" in line
        assert PREFIX in line
        assert "Error response from daemon: conflict" in line


def test_only_the_networks_docker_removed_are_counted(monkeypatch, warnings_logged):
    def run(cmd, capture_output=False, text=False, timeout=None):
        if _is_listing(cmd):
            stdout = "net1\nnet2\n" if cmd[1] == "network" else ""
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        refused = cmd == ["docker", "network", "rm", "net2"]
        return SimpleNamespace(
            returncode=1 if refused else 0,
            stdout="",
            stderr=(
                "Error response from daemon: network net2 has active endpoints\n"
                if refused
                else ""
            ),
        )

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed["networks"] == 1
    lines = warning_lines(warnings_logged)
    assert len(lines) == 1
    assert "remove Docker networks" in lines[0]
    assert "net2 has active endpoints" in lines[0]


def test_the_kinds_that_failed_are_reported_beside_the_counts(monkeypatch):
    def run(cmd, capture_output=False, text=False, timeout=None):
        if cmd[:2] == ["docker", "ps"]:
            raise OSError("docker daemon unreachable")
        if cmd[:2] == ["docker", "images"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="no daemon\n")
        if cmd == ["docker", "network", "rm", "net1"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="in use\n")
        stdout = "net1\n" if cmd[:3] == ["docker", "network", "ls"] else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed == {"containers": 0, "images": 0, "volumes": 0, "networks": 0}
    assert removed.failed_kinds == ["containers", "images", "networks"]


def test_a_cleanup_without_a_failure_reports_no_failed_kind(monkeypatch):
    def run(cmd, capture_output=False, text=False, timeout=None):
        return SimpleNamespace(
            returncode=0, stdout="id1\n" if _is_listing(cmd) else "", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed == {"containers": 1, "images": 1, "volumes": 1, "networks": 1}
    assert removed.failed_kinds == []


def test_each_docker_command_of_the_cleanup_has_a_time_limit(monkeypatch):
    limits = {"list": set(), "remove": set()}

    def run(cmd, capture_output=False, text=False, timeout=None):
        limits["list" if _is_listing(cmd) else "remove"].add(timeout)
        return SimpleNamespace(
            returncode=0, stdout="id1\n" if _is_listing(cmd) else "", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", run)

    NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert limits == {"list": {30}, "remove": {120}}


@pytest.mark.parametrize("step, seconds", [("list", 30), ("remove", 120)])
def test_a_docker_command_that_never_ends_fails_its_kind_and_the_others_go_on(
    monkeypatch, warnings_logged, step, seconds
):
    def run(cmd, capture_output=False, text=False, timeout=None):
        listing = _is_listing(cmd)
        if (cmd[1] == "ps" and step == "list") or (cmd[1] == "rm" and step == "remove"):
            raise subprocess.TimeoutExpired(cmd, timeout)
        return SimpleNamespace(
            returncode=0, stdout="id1\n" if listing else "", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed == {"containers": 0, "images": 1, "volumes": 1, "networks": 1}
    assert removed.failed_kinds == ["containers"]
    [line] = warning_lines(warnings_logged)
    assert f"{step} Docker containers" in line
    assert PREFIX in line
    assert f"{seconds} s" in line
    assert "id1" not in line


def test_networks_that_docker_does_not_remove_in_time_cost_one_limit(
    monkeypatch, warnings_logged
):
    removals = []

    def run(cmd, capture_output=False, text=False, timeout=None):
        if _is_listing(cmd):
            stdout = "net1\nnet2\nnet3\nnet4\n" if cmd[1] == "network" else ""
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        removals.append(cmd[-1])
        if cmd[-1] != "net1":
            raise subprocess.TimeoutExpired(cmd, timeout)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removals == ["net1", "net2"]
    assert removed["networks"] == 1
    assert removed.failed_kinds == ["networks"]
    assert len(warning_lines(warnings_logged)) == 1


def test_a_refusal_before_a_removal_that_never_ends_is_named_with_it(
    monkeypatch, warnings_logged
):
    removals = []

    def run(cmd, capture_output=False, text=False, timeout=None):
        if _is_listing(cmd):
            stdout = "net1\nnet2\nnet3\n" if cmd[1] == "network" else ""
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        removals.append(cmd[-1])
        if cmd[-1] != "net3":
            stderr = f"network {cmd[-1]} has active endpoints\nsecond line\n"
            return SimpleNamespace(returncode=1, stdout="", stderr=stderr)
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removals == ["net1", "net2", "net3"]
    assert removed.failed_kinds == ["networks"]
    [line] = warning_lines(warnings_logged)
    assert "remove Docker networks" in line
    assert "120 s" in line
    assert "network net1 has active endpoints" in line
    assert "net2" not in line
    assert "second line" not in line


def test_a_refusal_of_one_kind_is_not_named_with_the_next(monkeypatch, warnings_logged):
    def run(cmd, capture_output=False, text=False, timeout=None):
        if _is_listing(cmd):
            return SimpleNamespace(returncode=0, stdout="id1\n", stderr="")
        if cmd[1] == "rm":
            return SimpleNamespace(returncode=1, stdout="", stderr="id1 is in use\n")
        if cmd[1] == "rmi":
            raise subprocess.TimeoutExpired(cmd, timeout)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    removed = NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    assert removed.failed_kinds == ["containers", "images"]
    containers, images = warning_lines(warnings_logged)
    assert containers.endswith("(1 of 1 refused): id1 is in use")
    assert images.endswith("did not finish within 120 s")


@pytest.mark.parametrize(
    "stderr, named",
    [
        ("WARNING: No config file\n\n  WARNING: next\nNo daemon\n", "No daemon"),
        ("WARNING: first\nWARNING: next\n", "WARNING: first"),
    ],
    ids=["a_warning_before_the_error", "warnings_only"],
)
def test_the_error_named_is_not_a_warning_docker_printed_before_it(
    monkeypatch, warnings_logged, stderr, named
):
    def run(cmd, capture_output=False, text=False, timeout=None):
        return SimpleNamespace(returncode=1, stdout="", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", run)

    NetworkEnvironmentUtils.cleanup_docker_resources(PREFIX)

    lines = warning_lines(warnings_logged)
    assert len(lines) == 4
    for line in lines:
        assert line.endswith(f"with prefix '{PREFIX}': {named}")


def test_a_cleanup_result_shows_its_failed_kinds():
    removed = RemovedResourceCounts({"containers": 2}, ["images"])

    assert repr(removed) == (
        "RemovedResourceCounts({'containers': 2}, failed_kinds=['images'])"
    )


def test_a_copy_of_a_cleanup_result_keeps_its_own_failed_kinds():
    removed = RemovedResourceCounts({"containers": 2}, ["images"])

    copied = removed.copy()
    copied["containers"] = 3
    copied.failed_kinds.append("volumes")

    assert isinstance(copied, RemovedResourceCounts)
    assert copied.failed_kinds == ["images", "volumes"]
    assert removed == RemovedResourceCounts({"containers": 2}, ["images"])


def test_cleanup_results_that_differ_in_failed_kinds_are_unequal():
    removed = RemovedResourceCounts({"containers": 2}, ["images"])
    other = RemovedResourceCounts({"containers": 2}, ["volumes"])
    same = RemovedResourceCounts({"containers": 2}, ["images"])

    # Both operators are checked: dict gives each its own answer.
    assert not removed == other
    assert removed != other
    assert removed == same
    assert not removed != same


def test_a_cleanup_result_equals_the_plain_dictionary_of_its_counts():
    removed = RemovedResourceCounts({"containers": 2}, ["images"])

    assert removed == {"containers": 2}
    assert {"containers": 2} == removed
    assert not removed != {"containers": 2}
    assert removed != {"containers": 1}


def test_a_cleanup_result_is_built_from_a_list_of_kinds():
    removed = RemovedResourceCounts.fromkeys(["containers", "images"], 0)

    assert isinstance(removed, RemovedResourceCounts)
    assert removed == {"containers": 0, "images": 0}
    assert removed.failed_kinds == []

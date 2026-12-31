"""The count of a service's output files fills in the service's name.

A service lists its output files by name, and some of the names hold the
placeholder ``{service_name}``. A run's health record says how many of the listed
files are there, so the count looks for each file by the name it has on disk.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

from panther.core.outputs.service_health_analyzer import (
    ServiceHealth,
    ServiceHealthAnalyzer,
)

NAMED = [
    ("logs", "{service_name}.log"),
    ("pcap", "{service_name}.pcap"),
    ("analysis", "analysis_{service_name}.json"),
]


def analyze(
    log_dir: Path, service_name: str, patterns: list, files: List[str]
) -> ServiceHealth:
    """Return the health of a service whose log folder holds these empty files."""
    log_dir.mkdir(parents=True, exist_ok=True)
    for name in files:
        (log_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (log_dir / name).touch()
    return ServiceHealthAnalyzer().analyze_service(
        service_name, "iut", log_dir, patterns
    )


def counts(health: ServiceHealth) -> tuple:
    """Return how many files were found and how many were listed."""
    return health.output_files_found, health.output_files_expected


def test_a_file_named_after_the_service_is_found(tmp_path):
    """Two of the three listed files are there, so two are counted."""
    health = analyze(tmp_path, "client", NAMED, ["client.log", "client.pcap"])

    assert counts(health) == (2, 3)
    assert health.has_output_artifacts is True


def test_a_file_named_after_another_service_is_not_found(tmp_path):
    """The folder can hold the files of more than one service."""
    health = analyze(tmp_path, "client", NAMED, ["server.log", "server.pcap"])

    assert counts(health) == (0, 3)
    assert health.has_output_artifacts is False


def test_a_named_file_in_a_folder_of_the_list_is_found(tmp_path):
    """The folder in a listed name stays part of what is searched for."""
    patterns = [("pcap", "artifacts/{service_name}.pcap")]

    beside = analyze(tmp_path / "beside", "client", patterns, ["client.pcap"])
    inside = analyze(tmp_path / "inside", "client", patterns, ["artifacts/client.pcap"])

    assert (counts(beside), counts(inside)) == ((0, 1), (1, 1))


def test_the_saved_record_holds_the_corrected_count(tmp_path):
    """The record of every analyzed service names its own files."""
    managers = [
        SimpleNamespace(service_name=name, get_output_patterns=lambda: NAMED)
        for name in ("server", "client")
    ]
    for name in ("server", "client"):
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{name}.log").touch()

    records = [
        health.to_dict()
        for health in ServiceHealthAnalyzer().analyze_all_services(
            managers, lambda name: tmp_path / name
        )
    ]

    assert [r["output_files_found"] for r in records] == [1, 1]
    assert [r["output_completeness"] for r in records] == [pytest.approx(1 / 3)] * 2


@pytest.mark.parametrize("name", ["node[1]", "node*", "node?", "node**", "{node}"])
def test_a_special_character_in_the_name_stands_for_itself(tmp_path, name):
    """A service's name is text, not a pattern, and finds its own files only."""
    own = analyze(tmp_path / "own", name, NAMED, [f"{name}.log", f"{name}.pcap"])
    others = analyze(tmp_path / "others", name, NAMED, ["node1.log", "node1.pcap"])

    assert (counts(own), counts(others)) == ((2, 3), (0, 3))


def test_a_pattern_beside_the_name_stays_a_pattern(tmp_path):
    """Only the service's name is taken literally, not the rest of the entry."""
    patterns = [("trace", "{service_name}_*.pcap")]

    health = analyze(tmp_path, "node[1]", patterns, ["node[1]_eth0.pcap"])

    assert counts(health) == (1, 1)


@pytest.mark.parametrize("name", ["n" * 250, "/node"], ids=["too long", "from /"])
def test_a_name_that_no_file_can_have_counts_as_not_found(tmp_path, name):
    """The analysis goes on: the other listed files are still counted."""
    patterns = [*NAMED, ("stdout", "stdout.log")]

    health = analyze(tmp_path, name, patterns, ["stdout.log"])

    assert counts(health) == (1, 4)


def test_only_required_files_are_counted_when_a_list_marks_them(tmp_path):
    """A name that is filled in counts by its mark, as any other name does."""
    patterns = [
        ("logs", "{service_name}.log", True),
        ("pcap", "{service_name}.pcap", False),
        ("stdout", "stdout.log", True),
    ]

    health = analyze(tmp_path, "client", patterns, ["client.log", "client.pcap"])

    assert counts(health) == (1, 2)


@pytest.mark.parametrize(
    ("patterns", "expected"),
    [
        ([("stdout", "stdout.log"), ("qlog", "*.qlog"), ("keys", "*keys.log")], (2, 3)),
        (
            [("stdout", "stdout.log", True), ("qlog", "*.qlog"), ("x", "x", True)],
            (1, 2),
        ),
    ],
    ids=["no mark", "required mark"],
)
def test_a_list_without_the_placeholder_counts_as_before(tmp_path, patterns, expected):
    """Plain names and patterns are searched for as they are written."""
    health = analyze(tmp_path, "client", patterns, ["stdout.log", "a/b.qlog"])

    assert counts(health) == expected

"""The log statistics grade a record by its path inside the panther package.

A record whose module name and logger name match no feature is graded by the path
of the file that logged it. Only the part below the package counts: a folder above
the checkout may be called like a feature, or PANTHER, and says nothing about the
record. A file outside the package gets no feature from its path.

Each record goes through a real ``LogStatisticsHandler``, which grades it once for
``record.feature``, and on to its ``LogStatisticsCollector``, which grades it again
for the counts. The tests read both answers.
"""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

import panther
from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_handler import LogStatisticsHandler

PACKAGE = Path(panther.__file__).resolve().parent

NO_FEATURE = [None, {}]

# argv: the paths to grade. Neither "probe" nor "zz" matches a feature.
CHILD = """
import json
import logging
import sys

import panther
from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_handler import LogStatisticsHandler

graded = []
for path in sys.argv[1:]:
    collector = LogStatisticsCollector(track_performance=False)
    record = logging.LogRecord("zz", logging.INFO, path, 1, "a line", (), None)
    LogStatisticsHandler(collector).handle(record)
    counts = collector.get_real_time_stats()["message_distribution"]["by_feature"]
    graded.append([getattr(record, "feature", None), counts])
print("RESULT " + json.dumps({"panther": panther.__file__, "graded": graded}))
"""


@pytest.fixture
def grade(capsys):
    """Return a function that grades one record through a handler and a collector."""
    handlers = []

    def grade_record(path, name="zz"):
        collector = LogStatisticsCollector(track_performance=False)
        handler = LogStatisticsHandler(collector)
        handlers.append(handler)
        record = logging.LogRecord(name, logging.INFO, path, 1, "a line", (), None)
        handler.handle(record)

        # A failed look-up prints its error and leaves the record out of the buffer
        assert capsys.readouterr().out == ""
        stats = collector.get_real_time_stats()
        assert stats["buffer_info"]["current_size"] == 1
        counts = stats["message_distribution"]["by_feature"]
        return [getattr(record, "feature", None), counts]

    yield grade_record
    for handler in handlers:
        handler.close()


def grade_in_child(folder, paths):
    """Grade records in a child Python that imports panther from ``folder``.

    Args:
        folder: The folder that holds the child's panther package.
        paths: The path of each record.

    Returns:
        The two answers for each path.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(folder)
    completed = subprocess.run(
        [sys.executable, "-c", CHILD, *map(str, paths)],
        capture_output=True,
        text=True,
        env=env,
        # Not in ``folder``: the working folder is on the path first, links resolved
        cwd=folder.anchor,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    (line,) = [
        out for out in completed.stdout.splitlines() if out.startswith("RESULT ")
    ]
    result = json.loads(line[len("RESULT ") :])
    assert result["panther"] == str(folder / "panther" / "__init__.py")
    return result["graded"]


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("/srv/protocol-lab/probe.py", id="another-folder"),
        pytest.param(f"{PACKAGE}-docker/probe.py", id="name-starts-as-the-package"),
        pytest.param(f"{PACKAGE}/../docker/probe.py", id="up-and-out-of-the-package"),
        pytest.param("/srv/docker/panther/plugins/probe.py", id="another-panther"),
        pytest.param("panther/plugins/probe.py", id="relative"),
        pytest.param("<stdin>", id="no-file"),
        pytest.param("/srv/docker/\0/probe.py", id="not-a-path"),
        pytest.param("", id="empty"),
        pytest.param(None, id="none"),
    ],
)
def test_a_path_not_known_to_be_in_the_package_names_no_feature(
    path, grade, monkeypatch
):
    # Where the relative path would lead into the package
    monkeypatch.chdir(PACKAGE.parent)

    assert grade(path) == NO_FEATURE


def test_an_error_logged_outside_the_package_counts_under_no_folders_name():
    collector = LogStatisticsCollector(track_performance=False)

    collector.record_log_message(
        logging.LogRecord(
            "zz", logging.ERROR, "/srv/docker/probe.py", 1, "a line", (), None
        )
    )

    errors = collector.get_real_time_stats()["error_statistics"]
    assert errors["errors_by_feature"] == {"unknown": 1}


@pytest.mark.parametrize(
    "path", ["plugins/probe.py", "core/../plugins/probe.py"], ids=["plain", "dots"]
)
def test_a_path_in_the_package_names_the_feature_of_its_part_below_it(path, grade):
    assert grade(f"{PACKAGE}/{path}") == ["plugin_loading", {"plugin_loading": 1}]


def test_a_path_that_reaches_the_package_through_a_link_is_in_it(grade, tmp_path):
    link = tmp_path / "docker"
    link.symlink_to(PACKAGE, target_is_directory=True)

    assert grade(f"{link}/plugins/probe.py") == [
        "plugin_loading",
        {"plugin_loading": 1},
    ]
    assert grade(f"{link}/probe.py") == NO_FEATURE


@pytest.mark.parametrize(
    ("path", "name"),
    [
        pytest.param("/srv/docker/picoquic_probe.py", "zz", id="module-name"),
        pytest.param("/srv/docker/probe.py", "zz.picoquic", id="logger-name"),
    ],
)
def test_a_plugin_of_another_folder_is_still_graded_by_its_names(path, name, grade):
    assert grade(path, name) == ["quic_services", {"quic_services": 1}]


def test_the_folders_above_an_imported_package_name_no_feature(tmp_path):
    folder = tmp_path / "docker" / "PANTHER"
    folder.mkdir(parents=True)
    (folder / "panther").symlink_to(PACKAGE, target_is_directory=True)

    graded = grade_in_child(
        folder,
        [
            folder / "panther" / "probe.py",
            folder / "panther" / "plugins" / "probe.py",
            # The plugin factory loads a plugin by its resolved path
            PACKAGE / "plugins" / "probe.py",
            folder / "probe.py",
        ],
    )

    in_plugins = ["plugin_loading", {"plugin_loading": 1}]
    assert graded == [NO_FEATURE, in_plugins, in_plugins, NO_FEATURE]


def test_a_folder_linked_into_the_package_is_in_it(tmp_path):
    package = tmp_path / "docker" / "panther"
    package.mkdir(parents=True)
    for entry in PACKAGE.iterdir():
        if entry.name != "__pycache__":
            (package / entry.name).symlink_to(entry, entry.is_dir())

    folder = tmp_path / "docker-link"
    folder.symlink_to(package.parent, target_is_directory=True)

    # The plugins folder leads elsewhere, so only the path as written is below the
    # package, by the spelling it was imported by or by the package's own folder
    graded = grade_in_child(
        folder,
        [
            folder / "panther" / "probe.py",
            folder / "panther" / "plugins" / "probe.py",
            package.resolve() / "plugins" / "probe.py",
        ],
    )

    in_plugins = ["plugin_loading", {"plugin_loading": 1}]
    assert graded == [NO_FEATURE, in_plugins, in_plugins]

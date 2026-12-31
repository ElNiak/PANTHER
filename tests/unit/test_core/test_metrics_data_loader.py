"""Tests for MetricsDataLoader."""

import json
import os
import sys

import pytest

from panther.core.metrics import data_loader
from panther.core.metrics.data_loader import MetricsDataLoader


def write_metrics(experiment_dir, data):
    """Write ``data`` as an experiment directory's ``metrics/metrics.json``.

    Args:
        experiment_dir: The experiment directory, created if missing.
        data: The JSON-serialisable metrics to write.
    """
    metrics_dir = experiment_dir / "metrics"
    metrics_dir.mkdir(parents=True)
    with open(metrics_dir / "metrics.json", "w") as f:
        json.dump(data, f)


needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="a mode-000 folder stays readable to root, and needs POSIX modes",
)


@pytest.fixture
def lock_folder():
    """Make folders with mode 000, and give them back their mode at teardown.

    Yields:
        A function that creates a folder if needed, sets its mode to 000 and
        returns it.
    """
    locked = []

    def lock(folder):
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0)
        locked.append(folder)
        return folder

    yield lock
    for folder in locked:
        folder.chmod(0o700)


def repr_or_digits(value):
    """Return a test id for a value, short for a number of many digits.

    Args:
        value: The value a test is given.

    Returns:
        The value's ``repr``, or how many digits it has if they are over 20.
    """
    text = repr(value)
    return f"{len(text)}-digits" if len(text) > 20 else text


def make_metrics_json_a_folder(folder):
    """Make ``metrics/metrics.json`` under a folder a directory, not a file.

    Args:
        folder: The folder, created if missing.
    """
    (folder / "metrics" / "metrics.json").mkdir(parents=True)


@pytest.fixture
def sample_metrics_json():
    """Minimal valid metrics JSON matching MetricsExporter schema."""
    return {
        "export_metadata": {
            "timestamp": "2025-01-15T10:30:00",
            "panther_version": "1.0.0",
            "export_format": "json",
            "include_raw_data": True,
        },
        "summary": {
            "total_experiments": 1,
            "successful_experiments": 1,
            "failed_experiments": 0,
            "total_test_cases": 3,
            "successful_test_cases": 2,
            "failed_test_cases": 1,
            "total_execution_time": 42.5,
            "average_test_duration": 14.17,
            "error_count": 1,
        },
        "timing_metrics": {
            "test_case_duration": 14.2,
            "docker_build_duration": 28.3,
        },
        "resource_metrics": {
            "cpu_usage": {"average": 35.2, "peak": 78.5, "min": 5.1},
            "memory_usage": {"average": 62.0, "peak": 85.3, "min": 40.2},
            "samples_count": 50,
        },
        "phase_metrics": {
            "initialization": {
                "total_time": 2.1,
                "count": 1,
                "errors": 0,
                "success_rate": 1.0,
            },
            "execution": {
                "total_time": 38.0,
                "count": 3,
                "errors": 1,
                "success_rate": 0.67,
            },
        },
        "error_metrics": {
            "total_errors": 1,
            "error_categories": {"timeout": 1},
            "error_timeline": [
                {
                    "timestamp": 1705312200.0,
                    "phase": "execution",
                    "component": "client",
                    "error_type": "timeout",
                    "error_message": "Connection timed out",
                }
            ],
        },
        "raw_metrics": {
            "timing_metrics": {"test_case_duration": 14.2},
            "counters": {"tests_passed": 2, "tests_failed": 1},
            "gauges": {"process_cpu_percent": 35.2},
            "histograms": {},
            "resource_metrics": [
                {
                    "name": "cpu_percent",
                    "value": 35.2,
                    "timestamp": 1705312100.0,
                    "component": "resource_monitor",
                },
                {
                    "name": "cpu_percent",
                    "value": 40.1,
                    "timestamp": 1705312110.0,
                    "component": "resource_monitor",
                },
            ],
            "errors": [
                {
                    "name": "error_occurred",
                    "metric_type": "error",
                    "value": 1,
                    "timestamp": 1705312200.0,
                    "metadata": {
                        "error_type": "timeout",
                        "error_message": "Connection timed out",
                    },
                }
            ],
        },
    }


@pytest.fixture
def experiment_with_metrics(tmp_path, sample_metrics_json):
    """Create a fake experiment directory with metrics."""
    exp_dir = tmp_path / "2025-01-15_10-00-00_test_exp"
    metrics_dir = exp_dir / "metrics"
    metrics_dir.mkdir(parents=True)
    with open(metrics_dir / "metrics.json", "w") as f:
        json.dump(sample_metrics_json, f)
    return tmp_path, exp_dir


@pytest.fixture
def experiment_without_metrics(tmp_path):
    """Create a fake experiment directory without metrics."""
    exp_dir = tmp_path / "2025-01-15_10-00-00_no_metrics"
    exp_dir.mkdir(parents=True)
    return tmp_path, exp_dir


class TestFindLatestExperiment:
    def test_finds_latest_by_start_time(self, tmp_path):
        # The older folder was changed last: the choice is by the name.
        older = tmp_path / "2025-01-15_10-00-00_exp"
        newer = tmp_path / "2025-01-16_10-00-00_exp"
        older.mkdir()
        newer.mkdir()
        os.utime(older, (2000, 2000))
        os.utime(newer, (1000, 1000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        result = loader.find_latest_experiment()
        assert result is not None
        assert result == newer

    def test_skips_folders_not_named_by_timestamp(self, tmp_path):
        experiment = tmp_path / "2025-01-15_10-00-00_exp"
        stray = tmp_path / "ivy-iut-x"
        experiment.mkdir()
        stray.mkdir()
        os.utime(experiment, (1000, 1000))
        os.utime(stray, (2000, 2000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() == experiment

    def test_skips_names_with_another_suffix(self, tmp_path):
        experiment = tmp_path / "2025-01-15_10-00-00_exp"
        strays = [
            tmp_path / "2025-01-15_10-00-00.bak",
            tmp_path / "2025-01-15_10-00-00-copy",
            tmp_path / "2025-01-15_10-00-00_ex-p",
            tmp_path / "2025-01-15_10-00-00_",
            # A trailing newline: the whole name must match, and a pattern
            # ending in '$' would accept it.
            tmp_path / "2025-01-15_10-00-00\n",
            # The same timestamp written in Arabic-Indic digits (U+0660-0669).
            tmp_path
            / "".join(
                chr(0x0660 + int(c)) if c.isdigit() else c
                for c in "2025-01-15_10-00-00"
            ),
        ]
        write_metrics(experiment, {"timing_metrics": {}})
        os.utime(experiment, (1000, 1000))
        for stray in strays:
            write_metrics(stray, {"timing_metrics": {}})
            os.utime(stray, (2000, 2000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() == experiment
        assert loader.find_experiments_with_metrics() == [experiment]

    def test_accepts_a_bare_timestamp_and_a_sanitised_name(self, tmp_path):
        bare = tmp_path / "2025-01-15_10-00-00"
        named = tmp_path / "2025-01-16_10-00-00__x"
        write_metrics(bare, {"timing_metrics": {}})
        write_metrics(named, {"timing_metrics": {}})
        os.utime(bare, (1000, 1000))
        os.utime(named, (2000, 2000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() == named
        assert loader.find_experiments_with_metrics() == [named, bare]

    def test_returns_none_when_no_folder_is_named_by_timestamp(self, tmp_path):
        (tmp_path / "ivy-iut-x").mkdir()
        (tmp_path / "metrics").mkdir()

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() is None

    def test_returns_none_when_empty(self, tmp_path):
        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() is None

    def test_returns_none_when_dir_missing(self, tmp_path):
        loader = MetricsDataLoader(output_dir=tmp_path / "nonexistent")
        assert loader.find_latest_experiment() is None


class TestOrderOfExperiments:
    """Both finders put the experiment that started last first."""

    @staticmethod
    def make(root, names):
        """Make experiments with metrics, each changed later than the next one.

        Args:
            root: The output directory.
            names: The folders' names, in the order to expect.

        Returns:
            The folders, in the order given.
        """
        folders = [root / name for name in names]
        for index, folder in enumerate(folders):
            write_metrics(folder, {"timing_metrics": {}})
            os.utime(folder, (1000 + index, 1000 + index))
        return folders

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param(
                [
                    "2025-01-16_00-00-00",
                    "2025-01-15_23-59-59_a",
                    "2025-01-15_10-00-01",
                    "2025-01-15_10-00-00_z",
                    "2024-12-31_23-59-59_b",
                ],
                id="with-and-without-a-name",
            ),
            pytest.param(
                [
                    "2025-02-30_10-00-00_exp",
                    "2025-02-28_99-99-99_exp",
                    "2025-02-28_23-59-59_exp",
                    "0000-00-00_00-00-00_exp",
                ],
                id="times-that-are-no-real-date",
            ),
        ],
    )
    def test_the_start_time_decides(self, tmp_path, names):
        folders = self.make(tmp_path, names)

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() == folders[0]
        assert loader.find_experiments_with_metrics() == folders

    @pytest.mark.parametrize("changed_last", ["", "_a", "_b"])
    def test_the_modification_time_breaks_a_tie(self, tmp_path, changed_last):
        start = "2025-01-15_10-00-00"
        folders = self.make(tmp_path, [start, f"{start}_a", f"{start}_b"])
        last = tmp_path / f"{start}{changed_last}"
        os.utime(last, (2000, 2000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() == last
        found = loader.find_experiments_with_metrics()
        assert found == [last, *(f for f in reversed(folders) if f != last)]

    @pytest.mark.parametrize("listed", ["abc", "cba", "bca"])
    def test_the_name_breaks_a_tie_of_both_times(self, tmp_path, monkeypatch, listed):
        """The order in which the disk lists the folders does not show."""
        start = "2025-01-15_10-00-00"
        folders = self.make(tmp_path, [f"{start}_{letter}" for letter in listed])
        for folder in folders:
            os.utime(folder, (1000, 1000))
        monkeypatch.setattr(type(tmp_path), "iterdir", lambda path: iter(folders))

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() == tmp_path / f"{start}_c"
        assert loader.find_experiments_with_metrics() == sorted(folders, reverse=True)

    @pytest.mark.parametrize(
        "name", ["2025-01-20", "2025-01-20_exp", "2025-01-20_10-00", "9999"]
    )
    def test_a_name_without_a_whole_start_time_is_no_experiment(self, tmp_path, name):
        stray, folder = self.make(tmp_path, [name, "2025-01-15_10-00-00_exp"])
        os.utime(stray, (2000, 2000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_latest_experiment() == folder
        assert loader.find_experiments_with_metrics() == [folder]

    @pytest.mark.parametrize(
        "finder", ["find_latest_experiment", "find_experiments_with_metrics"]
    )
    def test_another_error_of_a_folder_is_raised(self, tmp_path, monkeypatch, finder):
        """Only a folder that is gone is skipped."""
        folder = self.make(tmp_path, ["2025-01-15_10-00-00_exp"])[0]
        stat = type(folder).stat
        is_dir = type(folder).is_dir

        def refuse(path, **options):
            if path == folder:
                raise PermissionError(13, "Permission denied", str(path))
            return stat(path, **options)

        monkeypatch.setattr(
            type(folder), "is_dir", lambda path: path == folder or is_dir(path)
        )
        monkeypatch.setattr(type(folder), "stat", refuse)
        with pytest.raises(PermissionError):
            getattr(MetricsDataLoader(output_dir=tmp_path), finder)()

    def test_a_link_counts_by_its_own_name(self, tmp_path):
        root = tmp_path / "outputs"
        elsewhere = tmp_path / "2025-01-20_10-00-00_target"
        write_metrics(elsewhere, {"timing_metrics": {}})
        folder = self.make(root, ["2025-01-15_10-00-00_exp"])[0]
        early = root / "2025-01-14_10-00-00_link"
        late = root / "2025-01-16_10-00-00_link"
        early.symlink_to(elsewhere)
        late.symlink_to(elsewhere)
        (root / "2025-01-17_10-00-00_link").symlink_to(tmp_path / "missing")

        loader = MetricsDataLoader(output_dir=root)
        assert loader.find_latest_experiment() == late
        assert loader.find_experiments_with_metrics() == [late, folder, early]

    def test_the_targets_modification_time_breaks_a_tie_of_links(self, tmp_path):
        """Neither the links' names nor their own times do."""
        root = tmp_path / "outputs"
        root.mkdir()
        links = [root / f"2025-01-15_10-00-00_{letter}" for letter in "ab"]
        for link, target_time, own_time in zip(links, (2000, 1000), (3000, 4000)):
            target = tmp_path / f"target{link.name[-2:]}"
            write_metrics(target, {"timing_metrics": {}})
            os.utime(target, (target_time, target_time))
            link.symlink_to(target)
            os.utime(link, (own_time, own_time), follow_symlinks=False)

        loader = MetricsDataLoader(output_dir=root)
        assert loader.find_latest_experiment() == links[0]
        assert loader.find_experiments_with_metrics() == links

    def test_the_latest_skips_a_folder_that_vanishes(self, tmp_path, monkeypatch):
        """The folder goes after the loader saw that it is one."""
        gone, left = self.make(
            tmp_path / "outputs", ["2025-01-16_10-00-00_exp", "2025-01-15_10-00-00_exp"]
        )
        is_dir = type(gone).is_dir

        def answer_and_move(path):
            answer = is_dir(path)
            if path == gone and answer:
                gone.rename(tmp_path / "moved")
            return answer

        monkeypatch.setattr(type(gone), "is_dir", answer_and_move)
        loader = MetricsDataLoader(output_dir=tmp_path / "outputs")
        assert loader.find_latest_experiment() == left
        assert (tmp_path / "moved").exists()

    def test_the_experiments_skip_a_folder_that_vanishes(self, tmp_path, monkeypatch):
        """The folder goes after the loader saw that its metrics.json is there."""
        gone, left = self.make(
            tmp_path / "outputs", ["2025-01-16_10-00-00_exp", "2025-01-15_10-00-00_exp"]
        )
        stat = type(gone).stat

        def answer_and_move(path, **options):
            answer = stat(path, **options)
            if path == gone / "metrics" / "metrics.json":
                gone.rename(tmp_path / "moved")
            return answer

        monkeypatch.setattr(type(gone), "stat", answer_and_move)
        loader = MetricsDataLoader(output_dir=tmp_path / "outputs")
        assert loader.find_experiments_with_metrics() == [left]
        assert (tmp_path / "moved").exists()

    def test_no_experiment_is_left_when_the_only_one_vanishes(
        self, tmp_path, monkeypatch
    ):
        gone = self.make(tmp_path / "outputs", ["2025-01-16_10-00-00_exp"])[0]
        is_dir = type(gone).is_dir

        def answer_and_move(path):
            answer = is_dir(path)
            if path == gone and answer:
                gone.rename(tmp_path / "moved")
            return answer

        monkeypatch.setattr(type(gone), "is_dir", answer_and_move)
        loader = MetricsDataLoader(output_dir=tmp_path / "outputs")
        assert loader.find_latest_experiment() is None
        assert (tmp_path / "moved").exists()


class TestFindExperimentsWithMetrics:
    def test_finds_experiments_with_metrics(self, experiment_with_metrics):
        root, exp_dir = experiment_with_metrics
        loader = MetricsDataLoader(output_dir=root)
        results = loader.find_experiments_with_metrics()
        assert len(results) == 1
        assert results[0] == exp_dir

    def test_excludes_experiments_without_metrics(self, experiment_without_metrics):
        root, _ = experiment_without_metrics
        loader = MetricsDataLoader(output_dir=root)
        results = loader.find_experiments_with_metrics()
        assert len(results) == 0

    def test_returns_empty_when_no_experiments(self, tmp_path):
        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_experiments_with_metrics() == []

    def test_returns_experiments_ordered_by_start_time_descending(self, tmp_path):
        exp_a = tmp_path / "2025-01-15_10-00-00_exp_a"
        exp_b = tmp_path / "2025-01-15_11-00-00_exp_b"
        exp_c = tmp_path / "2025-01-15_12-00-00_exp_c"

        for exp in (exp_a, exp_b, exp_c):
            metrics_dir = exp / "metrics"
            metrics_dir.mkdir(parents=True)
            with open(metrics_dir / "metrics.json", "w") as f:
                json.dump({"timing_metrics": {}}, f)

        os.utime(exp_a, (1000, 1000))
        os.utime(exp_b, (3000, 3000))
        os.utime(exp_c, (2000, 2000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        result = loader.find_experiments_with_metrics()

        assert len(result) == 3
        assert result == [exp_c, exp_b, exp_a]

    def test_skips_folders_not_named_by_timestamp(self, tmp_path):
        experiment = tmp_path / "2025-01-15_10-00-00_exp"
        stray = tmp_path / "ivy-iut-x"
        write_metrics(experiment, {"timing_metrics": {}})
        write_metrics(stray, {"timing_metrics": {}})
        os.utime(experiment, (1000, 1000))
        os.utime(stray, (2000, 2000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_experiments_with_metrics() == [experiment]

    @needs_permissions
    def test_leaves_out_a_folder_that_cannot_be_opened(self, tmp_path, lock_folder):
        experiment = tmp_path / "2025-01-15_10-00-00_exp"
        write_metrics(experiment, {"timing_metrics": {}})
        lock_folder(tmp_path / "2025-01-16_10-00-00_exp")

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_experiments_with_metrics() == [experiment]

    def test_leaves_out_a_metrics_json_that_is_a_folder(self, tmp_path):
        make_metrics_json_a_folder(tmp_path / "2025-01-15_10-00-00_exp")

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_experiments_with_metrics() == []


class TestFindSkippedFoldersWithMetrics:
    def test_lists_other_folders_holding_metrics_by_name(self, tmp_path):
        write_metrics(tmp_path / "2025-01-15_10-00-00_exp", {"timing_metrics": {}})
        write_metrics(tmp_path / "ivy-iut-x", {"timing_metrics": {}})
        write_metrics(tmp_path / "2025-01-15_10-00-00.bak", {"timing_metrics": {}})
        (tmp_path / "no-metrics").mkdir()
        (tmp_path / "notes.txt").write_text("not a folder\n")

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_skipped_folders_with_metrics() == [
            tmp_path / "2025-01-15_10-00-00.bak",
            tmp_path / "ivy-iut-x",
        ]

    def test_returns_empty_when_dir_missing(self, tmp_path):
        loader = MetricsDataLoader(output_dir=tmp_path / "nonexistent")
        assert loader.find_skipped_folders_with_metrics() == []

    @needs_permissions
    def test_leaves_out_a_folder_that_cannot_be_opened(self, tmp_path, lock_folder):
        write_metrics(tmp_path / "ivy-iut-x", {"timing_metrics": {}})
        lock_folder(tmp_path / "locked")

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_skipped_folders_with_metrics() == [tmp_path / "ivy-iut-x"]

    def test_leaves_out_a_metrics_json_that_is_a_folder(self, tmp_path):
        make_metrics_json_a_folder(tmp_path / "ivy-iut-x")

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_skipped_folders_with_metrics() == []


class TestFindUnreadableFolders:
    @needs_permissions
    def test_lists_the_folders_that_cannot_be_opened_by_name(
        self, tmp_path, lock_folder
    ):
        write_metrics(tmp_path / "2025-01-15_10-00-00_exp", {"timing_metrics": {}})
        write_metrics(tmp_path / "ivy-iut-x", {"timing_metrics": {}})
        (tmp_path / "no-metrics").mkdir()
        make_metrics_json_a_folder(tmp_path / "weird")
        lock_folder(tmp_path / "locked")
        lock_folder(tmp_path / "2025-01-16_10-00-00_exp")

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_unreadable_folders() == [
            tmp_path / "2025-01-16_10-00-00_exp",
            tmp_path / "locked",
        ]

    def test_returns_empty_when_every_folder_can_be_opened(self, tmp_path):
        write_metrics(tmp_path / "ivy-iut-x", {"timing_metrics": {}})
        (tmp_path / "no-metrics").mkdir()

        loader = MetricsDataLoader(output_dir=tmp_path)
        assert loader.find_unreadable_folders() == []

    def test_returns_empty_when_dir_missing(self, tmp_path):
        loader = MetricsDataLoader(output_dir=tmp_path / "nonexistent")
        assert loader.find_unreadable_folders() == []


class TestAnOutputFolderThatCannotBeSearched:
    @needs_permissions
    @pytest.mark.parametrize(
        "finder",
        [
            "find_latest_experiment",
            "find_experiments_with_metrics",
            "find_skipped_folders_with_metrics",
            "find_unreadable_folders",
        ],
    )
    def test_is_named_by_each_finder(self, tmp_path, lock_folder, finder):
        output_dir = lock_folder(tmp_path / "outputs")
        loader = MetricsDataLoader(output_dir=output_dir)
        with pytest.raises(OSError) as raised:
            getattr(loader, finder)()
        assert str(raised.value).startswith(
            f"Output folder {output_dir} could not be searched for metrics: "
        )

    @needs_permissions
    def test_is_named_inside_a_folder_that_may_not_be_entered(
        self, tmp_path, lock_folder
    ):
        output_dir = tmp_path / "closed" / "outputs"
        output_dir.mkdir(parents=True)
        lock_folder(tmp_path / "closed")
        with pytest.raises(OSError) as raised:
            MetricsDataLoader(output_dir=output_dir).find_latest_experiment()
        assert str(raised.value).startswith(
            f"Output folder {output_dir} could not be searched for metrics: "
        )

    @needs_permissions
    def test_is_named_without_its_control_characters(self, tmp_path, lock_folder):
        output_dir = lock_folder(tmp_path / "red\x1b[31mroot")
        with pytest.raises(OSError) as raised:
            MetricsDataLoader(output_dir=output_dir).find_latest_experiment()
        assert str(raised.value).startswith(
            f"Output folder '{tmp_path}/red\\x1b[31mroot' could not be searched "
        )


class TestReadMetricsFile:
    def test_gives_the_data_of_a_readable_file(self, tmp_path):
        write_metrics(tmp_path / "exp", {"timing_metrics": {}})
        read = MetricsDataLoader.read_metrics_file(tmp_path / "exp")
        assert read == ({"timing_metrics": {}}, None)

    def test_gives_neither_data_nor_error_for_a_missing_file(self, tmp_path):
        assert MetricsDataLoader.read_metrics_file(tmp_path) == (None, None)

    @pytest.mark.parametrize("content", [[1, 2], [], None, 5, "text", True])
    def test_gives_an_error_for_a_file_that_holds_no_object(self, tmp_path, content):
        write_metrics(tmp_path, content)
        data, error = MetricsDataLoader.read_metrics_file(tmp_path)
        assert data is None
        assert type(error) is TypeError
        assert str(error) == "its top level is not a JSON object"

    @pytest.mark.parametrize(
        ("content", "kind"),
        [
            (b"{", json.JSONDecodeError),
            (b"\xff\xfe{", UnicodeDecodeError),
            (b"[" * 200_000, RecursionError),
        ],
        ids=["cut-short", "not-utf-8", "nested-too-deep"],
    )
    def test_gives_the_error_of_an_unreadable_file(self, tmp_path, content, kind):
        (tmp_path / "metrics").mkdir()
        (tmp_path / "metrics" / "metrics.json").write_bytes(content)
        data, error = MetricsDataLoader.read_metrics_file(tmp_path)
        assert data is None
        assert type(error) is kind

    def test_gives_the_error_of_a_metrics_json_that_is_a_folder(self, tmp_path):
        make_metrics_json_a_folder(tmp_path)
        data, error = MetricsDataLoader.read_metrics_file(tmp_path)
        assert data is None
        assert isinstance(error, OSError)


class TestLoadMetrics:
    def test_loads_valid_json(self, experiment_with_metrics, sample_metrics_json):
        root, exp_dir = experiment_with_metrics
        loader = MetricsDataLoader(output_dir=root)
        data, path = loader.load_metrics(experiment_dir=exp_dir)
        assert data is not None
        assert data["export_metadata"]["panther_version"] == "1.0.0"
        assert path == exp_dir

    def test_auto_discovers_latest(self, experiment_with_metrics):
        root, exp_dir = experiment_with_metrics
        loader = MetricsDataLoader(output_dir=root)
        data, path = loader.load_metrics()
        assert data is not None
        assert path == exp_dir

    def test_returns_none_for_corrupt_json(self, tmp_path, monkeypatch, caplog):
        exp_dir = tmp_path / "corrupt_exp"
        metrics_dir = exp_dir / "metrics"
        metrics_dir.mkdir(parents=True)
        with open(metrics_dir / "metrics.json", "w") as f:
            f.write("{invalid json!!!")

        # A logger made by PANTHER's logging setup may not propagate, so the
        # handler is put on it, and is the only one to get the record
        monkeypatch.setattr(data_loader.logger, "handlers", [caplog.handler])
        monkeypatch.setattr(data_loader.logger, "propagate", False)
        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics(experiment_dir=exp_dir)
        assert data is None
        assert path == exp_dir
        [record] = caplog.records
        assert record.levelname == "WARNING"
        assert record.getMessage().startswith(
            f"Failed to load metrics from {metrics_dir / 'metrics.json'}: "
            "Expecting property name"
        )

    @pytest.mark.parametrize(
        ("content", "kind"),
        [
            pytest.param(b"\xff\xfe{", UnicodeDecodeError, id="not-utf-8"),
            pytest.param(b"[" * 200_000, RecursionError, id="nested-too-deep"),
            pytest.param(
                b"9" * 5000,
                ValueError,
                id="number-too-long",
                marks=pytest.mark.skipif(
                    not hasattr(sys, "set_int_max_str_digits"),
                    reason="this Python reads a number of any length",
                ),
            ),
            pytest.param(b"[1, 2]", TypeError, id="no-object"),
        ],
    )
    def test_keeps_the_error_of_a_file_unreadable_for_another_reason(
        self, tmp_path, monkeypatch, caplog, content, kind
    ):
        (tmp_path / "metrics").mkdir()
        metrics_file = tmp_path / "metrics" / "metrics.json"
        metrics_file.write_bytes(content)
        monkeypatch.setattr(data_loader.logger, "handlers", [caplog.handler])
        monkeypatch.setattr(data_loader.logger, "propagate", False)
        loader = MetricsDataLoader()

        assert loader.load_metrics(experiment_dir=tmp_path) == (None, tmp_path)

        assert type(loader.load_error) is kind
        [record] = caplog.records
        assert record.levelname == "WARNING"
        assert record.getMessage() == (
            f"Failed to load metrics from {metrics_file}: {loader.load_error}"
        )

    @needs_permissions
    def test_keeps_the_error_of_a_folder_that_cannot_be_opened(
        self, tmp_path, lock_folder
    ):
        write_metrics(tmp_path / "exp", {"timing_metrics": {}})
        lock_folder(tmp_path / "exp" / "metrics")
        loader = MetricsDataLoader()
        data, _ = loader.load_metrics(experiment_dir=tmp_path / "exp")
        assert data is None
        assert type(loader.load_error) is PermissionError

    def test_forgets_the_error_of_an_earlier_file(self, tmp_path):
        write_metrics(tmp_path / "bad", [1])
        write_metrics(tmp_path / "good", {"timing_metrics": {}})
        loader = MetricsDataLoader(output_dir=tmp_path / "outputs")
        loader.load_metrics(experiment_dir=tmp_path / "bad")
        assert loader.load_error is not None
        loader.load_metrics(experiment_dir=tmp_path / "good")
        assert loader.load_error is None
        loader.load_metrics(experiment_dir=tmp_path / "bad")
        loader.load_metrics(experiment_dir=tmp_path / "none")
        assert loader.load_error is None
        loader.load_metrics(experiment_dir=tmp_path / "bad")
        assert loader.load_metrics() == (None, None)
        assert loader.load_error is None

    def test_returns_none_for_missing_file(self, experiment_without_metrics):
        root, exp_dir = experiment_without_metrics
        loader = MetricsDataLoader(output_dir=root)
        data, path = loader.load_metrics(experiment_dir=exp_dir)
        assert data is None
        assert path == exp_dir

    def test_returns_none_when_no_experiments(self, tmp_path):
        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics()
        assert data is None
        assert path is None

    def test_load_metrics_selects_newest_experiment(self, tmp_path):
        """load_metrics() without experiment_dir picks the one started last."""
        older_exp = tmp_path / "2025-01-15_10-00-00_older_exp"
        newer_exp = tmp_path / "2025-01-15_11-00-00_newer_exp"

        for exp, value in ((older_exp, 1.0), (newer_exp, 9.9)):
            metrics_dir = exp / "metrics"
            metrics_dir.mkdir(parents=True)
            with open(metrics_dir / "metrics.json", "w") as f:
                json.dump({"timing_metrics": {"marker": value}}, f)

        os.utime(older_exp, (2000, 2000))
        os.utime(newer_exp, (1000, 1000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics()

        assert data is not None
        assert path == newer_exp
        assert data["timing_metrics"]["marker"] == 9.9

    def test_load_metrics_returns_none_when_latest_is_corrupt(self, tmp_path):
        older_exp = tmp_path / "2025-01-15_10-00-00_older_exp"
        older_metrics_dir = older_exp / "metrics"
        older_metrics_dir.mkdir(parents=True)
        with open(older_metrics_dir / "metrics.json", "w") as f:
            json.dump({"timing_metrics": {"test": 1.0}}, f)

        newer_exp = tmp_path / "2025-01-15_11-00-00_newer_exp"
        newer_metrics_dir = newer_exp / "metrics"
        newer_metrics_dir.mkdir(parents=True)
        with open(newer_metrics_dir / "metrics.json", "w") as f:
            f.write("not valid json{")

        os.utime(older_exp, (2000, 2000))
        os.utime(newer_exp, (1000, 1000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics()

        # The loader picks the latest experiment (newer_exp) and returns None
        # for corrupt data without falling back to older experiments.
        assert data is None
        assert path == newer_exp

    def test_auto_discovery_skips_a_newer_stray_folder(self, tmp_path):
        experiment = tmp_path / "2025-01-15_10-00-00_exp"
        stray = tmp_path / "ivy-iut-x"
        write_metrics(experiment, {"summary": {"total_experiments": 1}})
        write_metrics(stray, {"summary": {"total_experiments": 99}})
        os.utime(experiment, (1000, 1000))
        os.utime(stray, (2000, 2000))

        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics()

        assert path == experiment
        assert data == {"summary": {"total_experiments": 1}}


class TestGetAvailableMetrics:
    def test_extracts_timing_metrics(self, sample_metrics_json):
        loader = MetricsDataLoader()
        available = loader.get_available_metrics(sample_metrics_json)
        timing_names = [m["name"] for m in available if m["category"] == "timing"]
        assert "test_case_duration" in timing_names
        assert "docker_build_duration" in timing_names

    def test_extracts_resource_metrics(self, sample_metrics_json):
        loader = MetricsDataLoader()
        available = loader.get_available_metrics(sample_metrics_json)
        resource_names = [m["name"] for m in available if m["category"] == "resource"]
        assert "cpu_usage" in resource_names
        assert "memory_usage" in resource_names

    def test_extracts_phase_metrics(self, sample_metrics_json):
        loader = MetricsDataLoader()
        available = loader.get_available_metrics(sample_metrics_json)
        phase_names = [m["name"] for m in available if m["category"] == "phase"]
        assert "execution" in phase_names

    def test_extracts_error_metrics(self, sample_metrics_json):
        loader = MetricsDataLoader()
        available = loader.get_available_metrics(sample_metrics_json)
        error_names = [m["name"] for m in available if m["category"] == "error"]
        assert "errors" in error_names

    def test_extracts_raw_counters_and_gauges(self, sample_metrics_json):
        loader = MetricsDataLoader()
        available = loader.get_available_metrics(sample_metrics_json)
        counter_names = [m["name"] for m in available if m["category"] == "counters"]
        assert "tests_passed" in counter_names
        assert "tests_failed" in counter_names
        gauge_names = [m["name"] for m in available if m["category"] == "gauges"]
        assert "process_cpu_percent" in gauge_names

    def test_handles_empty_data(self):
        loader = MetricsDataLoader()
        available = loader.get_available_metrics({})
        assert available == []


class TestGetMetricValues:
    def test_gets_timing_values(self, sample_metrics_json):
        loader = MetricsDataLoader()
        values = loader.get_metric_values(sample_metrics_json, "test_case_duration")
        assert len(values) >= 1
        assert values[0]["value"] == 14.2
        assert values[0]["type"] == "timing"

    def test_gets_resource_breakdown(self, sample_metrics_json):
        loader = MetricsDataLoader()
        values = loader.get_metric_values(sample_metrics_json, "cpu_usage")
        assert len(values) >= 1
        names = [v["name"] for v in values]
        assert any("average" in n for n in names)

    def test_gets_raw_resource_timeseries(self, sample_metrics_json):
        loader = MetricsDataLoader()
        values = loader.get_metric_values(sample_metrics_json, "cpu_percent")
        assert len(values) >= 2
        assert all(v.get("timestamp") is not None for v in values)

    def test_gets_counter_values(self, sample_metrics_json):
        loader = MetricsDataLoader()
        values = loader.get_metric_values(sample_metrics_json, "tests_passed")
        assert len(values) == 1
        assert values[0]["value"] == 2

    def test_respects_limit(self, sample_metrics_json):
        loader = MetricsDataLoader()
        values = loader.get_metric_values(sample_metrics_json, "cpu_percent", limit=1)
        assert len(values) <= 1

    def test_returns_empty_for_unknown(self, sample_metrics_json):
        loader = MetricsDataLoader()
        values = loader.get_metric_values(sample_metrics_json, "nonexistent_metric")
        assert values == []

    def test_no_false_positive_error_data_for_unrelated_metrics(
        self, sample_metrics_json
    ):
        """Regression: 'name.lower() in "error"' matched 'e', 'or' and 'r'."""
        loader = MetricsDataLoader()
        for name in ("e", "or", "r", "ro", "rr", "cpu_usage"):
            values = loader.get_metric_values(sample_metrics_json, name)
            error_sources = [v for v in values if v.get("source") == "error_metrics"]
            assert (
                error_sources == []
            ), f"Metric '{name}' should not return error_metrics data"


class TestGetSummary:
    def test_includes_export_metadata(self, sample_metrics_json):
        loader = MetricsDataLoader()
        summary = loader.get_summary(sample_metrics_json)
        assert summary["export_timestamp"] == "2025-01-15T10:30:00"

    def test_includes_experiment_stats(self, sample_metrics_json):
        loader = MetricsDataLoader()
        summary = loader.get_summary(sample_metrics_json)
        assert summary["total_experiments"] == 1
        assert summary["error_count"] == 1

    def test_includes_timing_stats(self, sample_metrics_json):
        loader = MetricsDataLoader()
        summary = loader.get_summary(sample_metrics_json)
        assert summary["timing_metric_count"] == 2

    def test_includes_resource_stats(self, sample_metrics_json):
        loader = MetricsDataLoader()
        summary = loader.get_summary(sample_metrics_json)
        assert "avg_cpu" in summary
        assert "peak_cpu" in summary
        assert "avg_memory" in summary

    def test_includes_error_stats(self, sample_metrics_json):
        loader = MetricsDataLoader()
        summary = loader.get_summary(sample_metrics_json)
        assert summary["total_errors"] == 1
        assert summary["error_categories"] == {"timeout": 1}

    def test_handles_empty_data(self):
        loader = MetricsDataLoader()
        summary = loader.get_summary({})
        # Empty input may still produce zero-value defaults from resource/error checks
        assert "export_timestamp" not in summary
        assert "total_experiments" not in summary


class TestDataLoaderEdgeCases:
    """Edge cases: partial data, empty files, malformed structures."""

    def test_empty_json_object_loads_successfully(self, tmp_path):
        """A metrics.json containing {} should load without error."""
        exp_dir = tmp_path / "empty_json_exp"
        metrics_dir = exp_dir / "metrics"
        metrics_dir.mkdir(parents=True)
        with open(metrics_dir / "metrics.json", "w") as f:
            json.dump({}, f)

        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics(experiment_dir=exp_dir)
        assert data is not None
        assert data == {}
        assert path == exp_dir

    def test_empty_json_available_metrics(self):
        """get_available_metrics with empty dict returns empty list."""
        loader = MetricsDataLoader()
        available = loader.get_available_metrics({})
        assert available == []

    def test_empty_json_get_summary(self):
        """get_summary with empty dict returns empty/minimal summary."""
        loader = MetricsDataLoader()
        summary = loader.get_summary({})
        assert isinstance(summary, dict)

    def test_empty_json_get_metric_values(self):
        """get_metric_values with empty dict returns empty list."""
        loader = MetricsDataLoader()
        values = loader.get_metric_values({}, "anything")
        assert values == []

    def test_partial_structure_missing_sections(self):
        """Data with only some sections should not crash."""
        loader = MetricsDataLoader()
        partial = {
            "timing_metrics": {"build": 5.0},
            # No resource_metrics, error_metrics, etc.
        }
        available = loader.get_available_metrics(partial)
        assert len(available) >= 1
        names = [m["name"] for m in available]
        assert "build" in names

    def test_partial_structure_get_summary(self):
        """get_summary with partial data should still produce valid output."""
        loader = MetricsDataLoader()
        partial = {
            "summary": {
                "total_experiments": 5,
                "successful_experiments": 3,
                "failed_experiments": 2,
            },
        }
        summary = loader.get_summary(partial)
        assert summary["total_experiments"] == 5

    def test_metrics_dir_exists_but_no_json(self, tmp_path):
        """Experiment dir with metrics/ folder but no metrics.json inside."""
        exp_dir = tmp_path / "no_json_exp"
        metrics_dir = exp_dir / "metrics"
        metrics_dir.mkdir(parents=True)
        # No metrics.json created

        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics(experiment_dir=exp_dir)
        assert data is None
        assert path == exp_dir

    def test_metrics_json_is_empty_file(self, tmp_path):
        """metrics.json that is a zero-byte file should return None."""
        exp_dir = tmp_path / "empty_file_exp"
        metrics_dir = exp_dir / "metrics"
        metrics_dir.mkdir(parents=True)
        (metrics_dir / "metrics.json").write_text("")

        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics(experiment_dir=exp_dir)
        assert data is None
        assert path == exp_dir

    def test_metrics_json_is_array_not_object(self, tmp_path):
        """metrics.json containing a JSON array instead of object."""
        exp_dir = tmp_path / "array_exp"
        metrics_dir = exp_dir / "metrics"
        metrics_dir.mkdir(parents=True)
        with open(metrics_dir / "metrics.json", "w") as f:
            json.dump([1, 2, 3], f)

        loader = MetricsDataLoader(output_dir=tmp_path)
        data, path = loader.load_metrics(experiment_dir=exp_dir)
        # Valid JSON, but no named sections to read: refused like a damaged file
        assert data is None
        assert path == exp_dir
        assert isinstance(loader.load_error, TypeError)

    def test_nonexistent_output_dir(self):
        """Output dir that doesn't exist should return empty results."""
        loader = MetricsDataLoader(output_dir="/nonexistent/path/to/outputs")
        assert loader.find_latest_experiment() is None
        assert loader.find_experiments_with_metrics() == []
        data, path = loader.load_metrics()
        assert data is None
        assert path is None

    def test_resource_metrics_with_none_values(self):
        """Resource metrics containing None values should not crash."""
        loader = MetricsDataLoader()
        data = {
            "resource_metrics": {
                "cpu_usage": {"average": None, "peak": None, "min": None},
                "memory_usage": None,
                "samples_count": 0,
            },
        }
        summary = loader.get_summary(data)
        assert isinstance(summary, dict)

    def test_raw_metrics_with_unexpected_types(self):
        """raw_metrics sections with unexpected value types should not crash."""
        loader = MetricsDataLoader()
        data = {
            "raw_metrics": {
                "counters": {"test": "not_a_number"},
                "gauges": {"gauge": None},
                "histograms": {"hist": "invalid"},
                "resource_metrics": "not_a_list",
                "errors": "not_a_list",
            },
        }
        available = loader.get_available_metrics(data)
        assert isinstance(available, list)

    def test_phase_metrics_with_non_dict_values(self):
        """phase_metrics with non-dict phase entries should not crash."""
        loader = MetricsDataLoader()
        data = {
            "phase_metrics": {
                "setup": "invalid",
                "execution": {"total_time": 10, "count": 2},
            },
        }
        available = loader.get_available_metrics(data)
        phase_items = [m for m in available if m["category"] == "phase"]
        # Only "execution" should be included (count > 0)
        assert len(phase_items) == 1
        assert phase_items[0]["name"] == "execution"


class TestGetStatCards:
    """Tests for MetricsDataLoader.get_stat_cards()."""

    def test_returns_four_cards(self, sample_metrics_json):
        cards = MetricsDataLoader.get_stat_cards(sample_metrics_json)
        assert len(cards) == 4

    def test_card_titles(self, sample_metrics_json):
        cards = MetricsDataLoader.get_stat_cards(sample_metrics_json)
        titles = [c["title"] for c in cards]
        assert titles == [
            "Total Experiments",
            "Success Rate",
            "Total Execution Time",
            "Error Count",
        ]

    def test_total_experiments_value(self, sample_metrics_json):
        cards = MetricsDataLoader.get_stat_cards(sample_metrics_json)
        card = {c["title"]: c for c in cards}
        assert card["Total Experiments"]["value"] == 1
        assert card["Total Experiments"]["color"] == "blue"

    def test_success_rate_calculated_correctly(self, sample_metrics_json):
        cards = MetricsDataLoader.get_stat_cards(sample_metrics_json)
        card = {c["title"]: c for c in cards}
        # 1 successful / (1 successful + 0 failed) * 100 = 100.0%
        assert card["Success Rate"]["value"] == "100.0%"
        # no failed experiment -> green
        assert card["Success Rate"]["color"] == "green"

    def test_success_rate_counts_only_experiments_with_an_outcome(self):
        data = {
            "summary": {
                "total_experiments": 3,
                "successful_experiments": 1,
                "failed_experiments": 0,
            }
        }
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        assert card["Success Rate"]["value"] == "100.0%"
        assert card["Success Rate"]["color"] == "green"

    # Red as soon as one experiment failed, like the Error Count card.
    @pytest.mark.parametrize(
        ("total", "successes", "failures", "expected"),
        [
            (4, 3, 1, ("75.0%", "red")),
            (2, 1, 1, ("50.0%", "red")),
        ],
    )
    def test_success_rate_colour(self, total, successes, failures, expected):
        data = {
            "summary": {
                "total_experiments": total,
                "successful_experiments": successes,
                "failed_experiments": failures,
            }
        }
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        shown = (card["Success Rate"]["value"], card["Success Rate"]["color"])
        assert shown == expected

    def test_success_rate_red_when_more_failures(self):
        data = {
            "summary": {
                "total_experiments": 10,
                "successful_experiments": 3,
                "failed_experiments": 7,
                "error_count": 0,
                "total_execution_time": 10.0,
            }
        }
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        assert card["Success Rate"]["value"] == "30.0%"
        assert card["Success Rate"]["color"] == "red"

    def test_execution_time_formatted(self, sample_metrics_json):
        cards = MetricsDataLoader.get_stat_cards(sample_metrics_json)
        card = {c["title"]: c for c in cards}
        assert card["Total Execution Time"]["value"] == "42.50s"
        assert card["Total Execution Time"]["color"] == "purple"

    def test_error_count_green_when_zero(self):
        data = {
            "summary": {
                "total_experiments": 1,
                "successful_experiments": 1,
                "failed_experiments": 0,
                "error_count": 0,
                "total_execution_time": 5.0,
            }
        }
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        assert card["Error Count"]["value"] == 0
        assert card["Error Count"]["color"] == "green"

    def test_error_count_red_when_nonzero(self, sample_metrics_json):
        cards = MetricsDataLoader.get_stat_cards(sample_metrics_json)
        card = {c["title"]: c for c in cards}
        assert card["Error Count"]["value"] == 1
        assert card["Error Count"]["color"] == "red"

    def test_empty_summary_defaults(self):
        cards = MetricsDataLoader.get_stat_cards({})
        card = {c["title"]: c for c in cards}
        assert card["Total Experiments"]["value"] == 0
        assert card["Success Rate"]["value"] == "n/a"
        assert card["Success Rate"]["color"] == "grey"
        assert card["Total Execution Time"]["value"] == "n/a"
        assert card["Error Count"]["value"] == 0

    def test_success_rate_not_available_without_outcomes(self):
        data = {
            "summary": {
                "total_experiments": 1,
                "successful_experiments": 0,
                "failed_experiments": 0,
            }
        }
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        assert card["Success Rate"]["value"] == "n/a"
        assert card["Success Rate"]["color"] == "grey"

    def test_execution_time_not_available_when_missing(self):
        data = {
            "summary": {
                "total_experiments": 1,
                "successful_experiments": 1,
                "failed_experiments": 0,
                "total_execution_time": None,
            }
        }
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        assert card["Total Execution Time"]["value"] == "n/a"
        assert card["Total Execution Time"]["color"] == "purple"


class TestGetTimeseries:
    """Tests for MetricsDataLoader.get_timeseries()."""

    def test_groups_by_rounded_timestamp(self, sample_metrics_json):
        ts = MetricsDataLoader.get_timeseries(sample_metrics_json)
        # sample_metrics_json has two cpu_percent entries at timestamps
        # 1705312100.0 and 1705312110.0 -> rounded to 1705312100 and 1705312110
        assert len(ts) == 2
        assert ts[0]["timestamp"] < ts[1]["timestamp"]

    def test_entries_contain_metric_values(self, sample_metrics_json):
        ts = MetricsDataLoader.get_timeseries(sample_metrics_json)
        assert ts[0]["cpu_percent"] == 35.2
        assert ts[1]["cpu_percent"] == 40.1

    def test_multiple_metrics_at_same_timestamp(self):
        data = {
            "raw_metrics": {
                "resource_metrics": [
                    {
                        "name": "cpu_percent",
                        "value": 50.0,
                        "timestamp": 1000.0,
                        "component": "resource_monitor",
                    },
                    {
                        "name": "memory_percent",
                        "value": 70.0,
                        "timestamp": 1000.0,
                        "component": "resource_monitor",
                    },
                ]
            }
        }
        ts = MetricsDataLoader.get_timeseries(data)
        assert len(ts) == 1
        assert ts[0]["cpu_percent"] == 50.0
        assert ts[0]["memory_percent"] == 70.0
        assert ts[0]["timestamp"] == 1000

    def test_sorted_by_timestamp(self):
        data = {
            "raw_metrics": {
                "resource_metrics": [
                    {"name": "cpu", "value": 10, "timestamp": 3000.0},
                    {"name": "cpu", "value": 20, "timestamp": 1000.0},
                    {"name": "cpu", "value": 30, "timestamp": 2000.0},
                ]
            }
        }
        ts = MetricsDataLoader.get_timeseries(data)
        timestamps = [e["timestamp"] for e in ts]
        assert timestamps == [1000, 2000, 3000]

    def test_empty_resource_metrics_returns_empty(self):
        assert MetricsDataLoader.get_timeseries({}) == []
        assert MetricsDataLoader.get_timeseries({"raw_metrics": {}}) == []
        assert (
            MetricsDataLoader.get_timeseries({"raw_metrics": {"resource_metrics": []}})
            == []
        )

    def test_non_list_resource_metrics_returns_empty(self):
        data = {"raw_metrics": {"resource_metrics": "invalid"}}
        assert MetricsDataLoader.get_timeseries(data) == []

    def test_non_dict_raw_metrics_returns_empty(self):
        data = {"raw_metrics": "invalid"}
        assert MetricsDataLoader.get_timeseries(data) == []

    def test_skips_entries_without_timestamp(self):
        data = {
            "raw_metrics": {
                "resource_metrics": [
                    {"name": "cpu", "value": 10, "timestamp": 1000.0},
                    {"name": "cpu", "value": 20},  # no timestamp
                ]
            }
        }
        ts = MetricsDataLoader.get_timeseries(data)
        assert len(ts) == 1

    def test_keeps_a_none_value_that_no_other_replaces(self):
        # Kept, so that the chart can name it; a value of the same second counts.
        data = {
            "raw_metrics": {
                "resource_metrics": [
                    {"name": "cpu", "value": None, "timestamp": 1000.0},
                    {"name": "mem", "value": 80.0, "timestamp": 1000.0},
                    {"name": "mem", "value": None, "timestamp": 1000.1},
                    {"name": "disk", "timestamp": 1000.0},
                ]
            }
        }
        ts = MetricsDataLoader.get_timeseries(data)
        assert ts == [{"timestamp": 1000, "cpu": None, "mem": 80.0}]

    @pytest.mark.parametrize("readable_first", [True, False])
    @pytest.mark.parametrize(
        "unreadable",
        [None, "x", True, -5.0, float("nan"), float("inf"), 10**400, [1.0]],
        ids=repr_or_digits,
    )
    def test_no_unreadable_value_replaces_one_of_the_same_second(
        self, unreadable, readable_first
    ):
        values = [10.0, unreadable] if readable_first else [unreadable, 10.0]
        data = {
            "raw_metrics": {
                "resource_metrics": [
                    {"name": "cpu", "value": value, "timestamp": 1000.0 + index / 10}
                    for index, value in enumerate(values)
                ]
            }
        }
        assert MetricsDataLoader.get_timeseries(data) == [
            {"timestamp": 1000, "cpu": 10.0}
        ]

    def test_the_last_readable_value_of_a_second_counts(self):
        # Guard: as before.
        data = {
            "raw_metrics": {
                "resource_metrics": [
                    {"name": "cpu", "value": 20.0, "timestamp": 2.0},
                    {"name": "cpu", "value": 0, "timestamp": 2.1},
                ]
            }
        }
        assert MetricsDataLoader.get_timeseries(data) == [{"timestamp": 2, "cpu": 0}]

    @pytest.mark.parametrize(
        "timestamp",
        [None, True, False, "1000", [1000.0], {}, float("nan"), float("inf"), 10**400],
        ids=repr_or_digits,
    )
    def test_skips_entries_whose_timestamp_is_no_finite_number(self, timestamp):
        data = {
            "raw_metrics": {
                "resource_metrics": [
                    {"name": "cpu", "value": 10, "timestamp": timestamp},
                    {"name": "cpu", "value": 20, "timestamp": -3.0},
                ]
            }
        }
        assert MetricsDataLoader.get_timeseries(data) == [{"timestamp": -3, "cpu": 20}]

    def test_skips_non_dict_entries(self):
        data = {
            "raw_metrics": {
                "resource_metrics": [
                    "not_a_dict",
                    {"name": "cpu", "value": 10, "timestamp": 1000.0},
                ]
            }
        }
        ts = MetricsDataLoader.get_timeseries(data)
        assert len(ts) == 1


class TestGetPerformanceInsights:
    """Tests for MetricsDataLoader.get_performance_insights()."""

    def test_excellent_score_no_errors_no_alerts(self):
        data = {
            "summary": {
                "total_experiments": 5,
                "failed_experiments": 0,
                "error_count": 0,
            },
            "timing_metrics": {"setup": 2.0, "test": 5.0},
            "resource_metrics": {
                "cpu_usage": {"average": 40, "peak": 60},
                "memory_usage": {"average": 50, "peak": 70},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["performance_score"] == "excellent"
        assert insights["bottlenecks"] == []
        assert insights["alerts"] == []
        assert insights["recommendations"] == []

    def test_bottleneck_detected_for_slow_operation(self):
        data = {
            "summary": {"error_count": 0},
            "timing_metrics": {
                "fast_op": 3.0,
                "slow_build_duration": 25.0,
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert len(insights["bottlenecks"]) == 1
        bottleneck = insights["bottlenecks"][0]
        assert bottleneck["operation"] == "slow_build"
        assert bottleneck["average_time"] == 25.0
        assert bottleneck["total_time"] == 25.0
        assert bottleneck["call_count"] == 1

    def test_multiple_bottlenecks(self):
        data = {
            "summary": {"error_count": 0},
            "timing_metrics": {
                "op_a_duration": 15.0,
                "op_b_duration": 20.0,
                "op_c": 2.0,
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert len(insights["bottlenecks"]) == 2
        ops = {b["operation"] for b in insights["bottlenecks"]}
        assert "op_a" in ops
        assert "op_b" in ops

    def test_critical_cpu_alert(self):
        data = {
            "summary": {"error_count": 0},
            "resource_metrics": {
                "cpu_usage": {"average": 50, "peak": 98},
                "memory_usage": {"average": 50, "peak": 70},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert any("CPU usage reached 95%" in a for a in insights["alerts"])
        assert any("CPU-intensive" in r for r in insights["recommendations"])

    def test_warning_high_avg_cpu(self):
        data = {
            "summary": {"error_count": 0},
            "resource_metrics": {
                "cpu_usage": {"average": 85, "peak": 90},
                "memory_usage": {"average": 50, "peak": 70},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert any("High average CPU" in a for a in insights["alerts"])

    def test_critical_memory_alert(self):
        data = {
            "summary": {"error_count": 0},
            "resource_metrics": {
                "cpu_usage": {"average": 30, "peak": 50},
                "memory_usage": {"average": 60, "peak": 97},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert any("Memory usage reached 95%" in a for a in insights["alerts"])
        assert any("memory usage" in r for r in insights["recommendations"])

    def test_warning_high_avg_memory(self):
        data = {
            "summary": {"error_count": 0},
            "resource_metrics": {
                "cpu_usage": {"average": 30, "peak": 50},
                "memory_usage": {"average": 85, "peak": 90},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert any("High average memory" in a for a in insights["alerts"])

    def test_high_failure_rate_alert(self):
        data = {
            "summary": {
                "total_experiments": 10,
                "failed_experiments": 5,
                "error_count": 0,
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert any("failure rate" in a.lower() for a in insights["alerts"])

    # The alert divides by the experiments that recorded an outcome, as the
    # Success Rate card does. The performance score counts the alerts, so it
    # moves with the alert.
    @pytest.mark.parametrize(
        ("total", "successes", "failures", "alerts", "score"),
        [
            (10, 2, 1, ["Warning: High failure rate (33%)"], "good"),
            (4, 0, 1, ["Warning: High failure rate (100%)"], "good"),
            # Guards: no alert whether the rate divides by the outcomes or by
            # the total.
            (10, 9, 1, [], "excellent"),
            (5, 0, 0, [], "excellent"),
            # Guard: exactly 20% does not alert; the threshold is strict.
            (5, 4, 1, [], "excellent"),
        ],
    )
    def test_failure_rate_counts_only_experiments_with_an_outcome(
        self, total, successes, failures, alerts, score
    ):
        data = {
            "summary": {
                "total_experiments": total,
                "successful_experiments": successes,
                "failed_experiments": failures,
                "error_count": 0,
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["alerts"] == alerts
        assert insights["performance_score"] == score

    def test_poor_score_with_errors(self):
        data = {
            "summary": {"error_count": 3},
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["performance_score"] == "poor"

    def test_good_score_few_alerts_no_errors(self):
        data = {
            "summary": {"error_count": 0},
            "resource_metrics": {
                "cpu_usage": {"average": 85, "peak": 90},
                "memory_usage": {"average": 50, "peak": 70},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        # 1 alert (high avg CPU) but no errors -> "good"
        assert insights["performance_score"] == "good"

    def test_fair_score_many_alerts_no_errors(self):
        data = {
            "summary": {
                "total_experiments": 10,
                "failed_experiments": 5,
                "error_count": 0,
            },
            "resource_metrics": {
                "cpu_usage": {"average": 85, "peak": 98},
                "memory_usage": {"average": 85, "peak": 98},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        # Critical CPU, critical memory, high failure rate = 5 alerts + recs -> "fair"
        assert len(insights["alerts"]) >= 3
        assert insights["performance_score"] == "fair"

    def test_empty_data_returns_unknown(self):
        insights = MetricsDataLoader.get_performance_insights({})
        assert insights["performance_score"] == "excellent"
        assert insights["bottlenecks"] == []
        assert insights["alerts"] == []
        assert insights["recommendations"] == []

    def test_non_numeric_timing_values_ignored(self):
        data = {
            "summary": {"error_count": 0},
            "timing_metrics": {
                "valid_duration": 15.0,
                "invalid": "not_a_number",
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert len(insights["bottlenecks"]) == 1
        assert insights["bottlenecks"][0]["operation"] == "valid"

    def test_non_dict_resource_metrics_handled(self):
        data = {
            "summary": {"error_count": 0},
            "resource_metrics": "invalid",
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["alerts"] == []


class TestUnreadableFiguresShowAsNotAvailable:
    """A count, a time, an average or a peak that is no number reads 'n/a'.

    The exporter writes numbers, but a hand-made or older metrics.json may hold
    a boolean, a string, null, a list, a negative, an infinite or a too large
    number there. Such a figure is unreadable, which is neither missing nor 0: its
    card is grey, but for the time card, which keeps its purple, and the summary
    shows 'n/a' or leaves its line out. The insights give no score only for a
    figure that the score reads: the error count, the error total, the two outcome
    counts, the averages and the peaks. Every figure of a summary or an error
    section that is not a mapping is unreadable too. A missing key keeps a reading
    of its own.
    """

    # Guards: a time that is no number read n/a already, as a missing one does,
    # and a number was shown.
    @pytest.mark.parametrize(
        ("summary", "expected"),
        [
            # A boolean is an int to isinstance, so True read as '1.00s'.
            ({"total_execution_time": True}, "n/a"),
            ({"total_execution_time": -5.0}, "n/a"),
            ({"total_execution_time": "42.5"}, "n/a"),
            ({"total_execution_time": 0}, "0.00s"),
        ],
    )
    def test_the_time_card_shows_only_a_number(self, summary, expected):
        cards = MetricsDataLoader.get_stat_cards({"summary": summary})
        card = {c["title"]: c for c in cards}
        assert card["Total Execution Time"]["value"] == expected
        assert card["Total Execution Time"]["color"] == "purple"

    @pytest.mark.parametrize(
        ("successes", "failures", "expected"),
        [
            (None, 1, ("n/a", "grey")),
            (2, None, ("n/a", "grey")),
            ("2", 2, ("n/a", "grey")),
            # A negative count gave a rate outside 0-100%: 150.0% and -100.0%.
            (3, -1, ("n/a", "grey")),
            (-1, 2, ("n/a", "grey")),
            # Guard: read as 0, this success count left no outcome to rate.
            (True, 0, ("n/a", "grey")),
        ],
    )
    def test_the_success_rate_card_reads_only_counts(
        self, successes, failures, expected
    ):
        data = {
            "summary": {
                "successful_experiments": successes,
                "failed_experiments": failures,
            }
        }
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        shown = (card["Success Rate"]["value"], card["Success Rate"]["color"])
        assert shown == expected

    @pytest.mark.parametrize("failures", [True, False])
    def test_a_boolean_failure_count_gives_no_rate_and_no_score(self, failures):
        # Read as 0, it gave a green 100.0% and an 'excellent' score.
        data = {
            "summary": {
                "successful_experiments": 3,
                "failed_experiments": failures,
                "error_count": 0,
            }
        }
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        assert card["Success Rate"]["value"] == "n/a"
        assert card["Success Rate"]["color"] == "grey"
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["performance_score"] == "unknown"

    @pytest.mark.parametrize(
        "total", [None, "5", -3, float("nan"), True, [5], {"count": 5}]
    )
    def test_the_total_card_reads_only_a_count(self, total):
        cards = MetricsDataLoader.get_stat_cards(
            {"summary": {"total_experiments": total}}
        )
        card = {c["title"]: c for c in cards}
        assert card["Total Experiments"]["value"] == "n/a"
        assert card["Total Experiments"]["color"] == "grey"

    @pytest.mark.parametrize("error_count", [None, "3", -2, True, False])
    def test_the_error_card_reads_only_a_count(self, error_count):
        data = {"summary": {"total_experiments": 1, "error_count": error_count}}
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        assert card["Error Count"]["value"] == "n/a"
        assert card["Error Count"]["color"] == "grey"

    def test_the_cards_read_a_missing_key_as_no_count_and_no_time(self):
        # Guard: a missing key is not unreadable, and reads as it always did.
        cards = MetricsDataLoader.get_stat_cards(
            {"summary": {"successful_experiments": 3}}
        )
        assert [(c["title"], c["value"], c["color"]) for c in cards] == [
            ("Total Experiments", 0, "blue"),
            ("Success Rate", "100.0%", "green"),
            ("Total Execution Time", "n/a", "purple"),
            ("Error Count", 0, "green"),
        ]

    @pytest.mark.parametrize("summary", [None, [1, 2], [], "summary", 0, False])
    def test_the_cards_read_no_figure_of_a_summary_that_is_not_a_mapping(self, summary):
        # Read as an empty one, it showed 0 errors in green.
        cards = MetricsDataLoader.get_stat_cards({"summary": summary})
        assert [(c["title"], c["value"], c["color"]) for c in cards] == [
            ("Total Experiments", "n/a", "grey"),
            ("Success Rate", "n/a", "grey"),
            ("Total Execution Time", "n/a", "purple"),
            ("Error Count", "n/a", "grey"),
        ]

    @pytest.mark.parametrize("total_time", [True, "42.5", -1.0, None])
    def test_the_summary_shows_a_time_that_is_not_a_number_as_unavailable(
        self, total_time
    ):
        data = {"summary": {"total_experiments": 1, "total_execution_time": total_time}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["total_experiments"] == 1
        assert summary["total_execution_time"] == "n/a"

    def test_the_summary_shows_a_count_that_is_not_a_number_as_unavailable(self):
        data = {
            "summary": {
                "total_experiments": 2,
                "successful_experiments": None,
                "failed_experiments": -1,
                "total_test_cases": "4",
                "error_count": True,
            }
        }
        summary = MetricsDataLoader().get_summary(data)
        counts = [
            summary[key]
            for key in (
                "total_experiments",
                "successful_experiments",
                "failed_experiments",
                "total_test_cases",
                "error_count",
            )
        ]
        assert counts == [2, "n/a", "n/a", "n/a", "n/a"]

    def test_the_summary_shows_an_unreadable_total_beside_readable_counts(self):
        data = {"summary": {"total_experiments": None, "successful_experiments": 1}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["total_experiments"] == "n/a"
        assert summary["successful_experiments"] == 1

    def test_the_summary_reads_a_missing_count_as_zero_and_leaves_out_a_time(self):
        # Guard: a missing key is not unreadable, and reads as it always did.
        summary = MetricsDataLoader().get_summary({"summary": {"error_count": 2}})
        assert summary["error_count"] == 2
        assert [
            summary[key]
            for key in (
                "total_experiments",
                "successful_experiments",
                "failed_experiments",
                "total_test_cases",
            )
        ] == [0, 0, 0, 0]
        assert "total_execution_time" not in summary

    @pytest.mark.parametrize("not_a_mapping", [None, [1, 2], [], "summary", 0])
    def test_the_summary_reads_no_figure_of_a_summary_that_is_not_a_mapping(
        self, not_a_mapping
    ):
        summary = MetricsDataLoader().get_summary({"summary": not_a_mapping})
        overview_keys = [
            "total_experiments",
            "successful_experiments",
            "failed_experiments",
            "total_test_cases",
            "error_count",
            "total_execution_time",
        ]
        assert [summary[key] for key in overview_keys] == ["n/a"] * 6

    # Guard: without a summary, or with an empty one, there was never a line.
    @pytest.mark.parametrize("data", [{}, {"summary": {}}])
    def test_the_summary_has_no_overview_line_without_a_figure(self, data):
        assert MetricsDataLoader().get_summary(data) == {
            "resource_samples": 0,
            "total_errors": 0,
        }

    @pytest.mark.parametrize("not_a_mapping", [None, [1, 2], [], "errors", 0])
    def test_no_figure_of_an_error_section_that_is_not_a_mapping_is_read(
        self, not_a_mapping
    ):
        data = {"error_metrics": not_a_mapping}
        assert MetricsDataLoader().get_summary(data)["total_errors"] == "n/a"
        insights = MetricsDataLoader.get_performance_insights(
            {"summary": {"error_count": 0}, **data}
        )
        assert insights["performance_score"] == "unknown"

    @pytest.mark.parametrize(
        ("section", "average_key", "peak_key"),
        [
            ("cpu_usage", "avg_cpu", "peak_cpu"),
            ("memory_usage", "avg_memory", "peak_memory"),
        ],
    )
    @pytest.mark.parametrize(
        ("usage", "expected"),
        [
            # An unreadable peak leaves out its own line and keeps the average's;
            # as 0.0% it stood below the average.
            ({"average": 50.0, "peak": None}, ("50.0%", None)),
            ({"average": 50.0, "peak": "60"}, ("50.0%", None)),
            ({"average": 50.0, "peak": True}, ("50.0%", None)),
            ({"average": 50.0, "peak": -3.0}, ("50.0%", None)),
            ({"average": 50.0, "peak": float("nan")}, ("50.0%", None)),
            ({"average": 50.0, "peak": [60.0]}, ("50.0%", None)),
            # An unreadable average leaves out its own line and keeps a
            # readable peak's.
            ({"average": "50", "peak": 60.0}, (None, "60.0%")),
            ({"average": True, "peak": 60.0}, (None, "60.0%")),
            ({"average": float("nan"), "peak": 60.0}, (None, "60.0%")),
            ({"average": None, "peak": 60.0}, (None, "60.0%")),
            ({"average": -5.0, "peak": 60.0}, (None, "60.0%")),
            ({"average": {"value": 50.0}, "peak": 60.0}, (None, "60.0%")),
            # Guards: an average that is no number already left both lines out,
            # which is still right when the peak is unreadable or missing.
            ({"average": "50", "peak": True}, (None, None)),
            ({"average": "50"}, (None, None)),
            # Guards: a missing key is not unreadable. A missing peak reads 0.0%
            # beside its average, and a missing average leaves both lines out.
            ({"average": 50.0}, ("50.0%", "0.0%")),
            ({"peak": 60.0}, (None, None)),
            ({"peak": None}, (None, None)),
            # Guard: two numbers were always shown.
            ({"average": 50.0, "peak": 60.0}, ("50.0%", "60.0%")),
        ],
    )
    def test_the_summary_reads_each_resource_figure_on_its_own(
        self, section, average_key, peak_key, usage, expected
    ):
        data = {"resource_metrics": {section: usage, "samples_count": 1}}
        summary = MetricsDataLoader().get_summary(data)
        assert (summary.get(average_key), summary.get(peak_key)) == expected

    @pytest.mark.parametrize("samples", ["3", None, True, -2])
    def test_the_summary_shows_an_unreadable_sample_count_as_unavailable(self, samples):
        data = {"resource_metrics": {"samples_count": samples}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["resource_samples"] == "n/a"

    @pytest.mark.parametrize("total_errors", ["3", None, True, -2])
    def test_the_summary_shows_an_unreadable_error_total_as_unavailable(
        self, total_errors
    ):
        data = {"error_metrics": {"total_errors": total_errors}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["total_errors"] == "n/a"

    def test_the_summary_reads_a_missing_sample_count_and_error_total_as_zero(self):
        # Guard: a missing key is not unreadable, and reads as it always did.
        summary = MetricsDataLoader().get_summary({})
        assert summary["resource_samples"] == 0
        assert summary["total_errors"] == 0

    @pytest.mark.parametrize("duration", ["4", None, True, -4.0])
    def test_an_unreadable_timing_value_makes_the_total_unavailable(self, duration):
        # The count beside it still counts every timing value.
        data = {"timing_metrics": {"setup": 2.5, "teardown": duration}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["timing_metric_count"] == 2
        assert summary["total_timing"] == "n/a"

    def test_a_timing_value_that_is_the_only_one_is_counted_when_unreadable(self):
        data = {"timing_metrics": {"setup": None}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["timing_metric_count"] == 1
        assert summary["total_timing"] == "n/a"

    def test_the_summary_adds_up_readable_timing_values(self):
        # Guard: numbers were always added up.
        data = {"timing_metrics": {"setup": 2.5, "teardown": 4}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["timing_metric_count"] == 2
        assert summary["total_timing"] == "6.50s"

    # Guard: without a timing value there was never a timing line.
    @pytest.mark.parametrize("data", [{}, {"timing_metrics": {}}])
    def test_the_summary_has_no_timing_line_without_a_timing_value(self, data):
        summary = MetricsDataLoader().get_summary(data)
        assert "timing_metric_count" not in summary
        assert "total_timing" not in summary

    def test_the_summary_shows_an_unreadable_category_count_as_unavailable(self):
        categories = {"timeout": None, "crash": True, "refused": 2}
        data = {"error_metrics": {"total_errors": 2, "error_categories": categories}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["error_categories"] == {
            "timeout": "n/a",
            "crash": "n/a",
            "refused": 2,
        }
        # The loaded data itself keeps its values.
        assert categories == {"timeout": None, "crash": True, "refused": 2}

    def test_the_summary_leaves_out_error_categories_that_are_not_a_mapping(self):
        # Passed on as it was, a list stopped `panther metrics summary`.
        data = {"error_metrics": {"total_errors": 2, "error_categories": ["timeout"]}}
        summary = MetricsDataLoader().get_summary(data)
        assert "error_categories" not in summary
        assert summary["total_errors"] == 2

    @pytest.mark.parametrize("huge", [1e308, 10**308], ids=["float", "int"])
    def test_a_timing_sum_that_is_not_finite_is_unavailable(self, huge):
        data = {"timing_metrics": {"setup": huge, "teardown": huge}}
        summary = MetricsDataLoader().get_summary(data)
        assert summary["timing_metric_count"] == 2
        assert summary["total_timing"] == "n/a"

    def test_the_time_of_a_whole_run_or_test_is_not_added_up(self):
        # These hold the time of the steps, which are timed too.
        steps = {"timing.execute_steps_a": 30.0, "timing.test_case_setup_a": 1.5}
        whole = {
            "total_execution_time": 70.0,
            "test_case_a_duration": 60.0,
            "test_case_two\nlines_duration": 60.0,
            "timing.test_case_total_a": 59.0,
        }
        summary = MetricsDataLoader().get_summary(
            {"timing_metrics": {**steps, **whole}}
        )
        assert summary["timing_metric_count"] == 2
        assert summary["total_timing"] == "31.50s"
        insights = MetricsDataLoader.get_performance_insights(
            {"timing_metrics": {**steps, **whole}}
        )
        assert [b["operation"] for b in insights["bottlenecks"]] == [
            "timing.execute_steps_a"
        ]
        # Without a step there is no total, unreadable whole times included.
        summary = MetricsDataLoader().get_summary(
            {"timing_metrics": {**whole, "total_execution_time": None}}
        )
        assert "timing_metric_count" not in summary
        assert "total_timing" not in summary

    @pytest.mark.parametrize(
        ("successes", "failures", "alerts"),
        [
            # Guard: read as 0, this failure count was below the alert's rate.
            (1, None, []),
            (None, 1, []),
            # A negative count gave a rate of 200%.
            (-1, 2, []),
            # Guard: read as 0, this failure count was below the alert's rate.
            (3, -1, []),
        ],
    )
    def test_the_failure_rate_alert_reads_only_counts(
        self, successes, failures, alerts
    ):
        data = {
            "summary": {
                "successful_experiments": successes,
                "failed_experiments": failures,
                "error_count": 0,
            }
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["alerts"] == alerts

    @pytest.mark.parametrize(
        "usage",
        [
            {"average": 50.0, "peak": None},
            {"average": None, "peak": 60.0},
            {"average": "85", "peak": "98"},
            {"average": True, "peak": True},
        ],
    )
    def test_the_resource_alerts_read_only_numbers(self, usage):
        data = {
            "summary": {"error_count": 0},
            "resource_metrics": {"cpu_usage": usage, "memory_usage": usage},
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["alerts"] == []
        assert insights["performance_score"] == "unknown"

    @pytest.mark.parametrize("section", ["cpu_usage", "memory_usage"])
    @pytest.mark.parametrize("figure", ["average", "peak"])
    @pytest.mark.parametrize(
        "value", ["50", None, -5.0, float("nan"), True, [50.0], {"value": 50.0}]
    )
    def test_one_unreadable_resource_figure_leaves_no_score(
        self, section, figure, value
    ):
        usage = {"average": 50.0, "peak": 60.0, figure: value}
        data = {"summary": {"error_count": 0}, "resource_metrics": {section: usage}}
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["alerts"] == []
        assert insights["performance_score"] == "unknown"

    @pytest.mark.parametrize(
        ("section", "usage", "alerts", "recommendations"),
        [
            (
                "cpu_usage",
                {"average": 85.0, "peak": None},
                ["Warning: High average CPU usage"],
                [],
            ),
            (
                "cpu_usage",
                {"average": None, "peak": 98.0},
                ["Critical: CPU usage reached 95%+"],
                ["Consider reducing CPU-intensive operations"],
            ),
            (
                "memory_usage",
                {"average": 85.0, "peak": None},
                ["Warning: High average memory usage"],
                [],
            ),
            (
                "memory_usage",
                {"average": None, "peak": 98.0},
                ["Critical: Memory usage reached 95%+"],
                ["Consider optimizing memory usage"],
            ),
        ],
    )
    def test_an_unreadable_figure_does_not_stop_the_other_figures_alert(
        self, section, usage, alerts, recommendations
    ):
        data = {"summary": {"error_count": 0}, "resource_metrics": {section: usage}}
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["alerts"] == alerts
        assert insights["recommendations"] == recommendations
        assert insights["performance_score"] == "unknown"

    @pytest.mark.parametrize("error_count", [None, "3", -1, True, False])
    def test_the_score_reads_only_an_error_count(self, error_count):
        # Read as 0, an unreadable error count scored 'excellent'.
        data = {"summary": {"error_count": error_count}}
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["performance_score"] == "unknown"

    @pytest.mark.parametrize(
        ("summary", "total_errors", "score"),
        [
            ({"error_count": 0}, 5, "poor"),
            ({"total_experiments": 1}, 5, "poor"),
            ({"error_count": 3}, 0, "poor"),
            ({"error_count": 0}, 0, "excellent"),
            ({"error_count": 0}, None, "unknown"),
            ({"error_count": 3}, None, "unknown"),
            ({"error_count": None}, 5, "unknown"),
        ],
    )
    def test_the_score_reads_the_error_sections_total_too(
        self, summary, total_errors, score
    ):
        # A green 'excellent' stood beside 'Total Errors 5' in red.
        data = {"summary": summary, "error_metrics": {"total_errors": total_errors}}
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["performance_score"] == score

    def test_two_alerts_do_not_hide_an_unreadable_figure(self):
        data = {
            "summary": {"error_count": 0},
            "resource_metrics": {
                "cpu_usage": {"average": 50.0, "peak": 98.0},
                "memory_usage": {"average": 85.0, "peak": None},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["alerts"] == [
            "Critical: CPU usage reached 95%+",
            "Warning: High average memory usage",
        ]
        assert insights["performance_score"] == "unknown"

    @pytest.mark.parametrize("key", ["successful_experiments", "failed_experiments"])
    def test_an_unreadable_outcome_count_leaves_no_score(self, key):
        data = {"summary": {"error_count": 0, key: None}}
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["performance_score"] == "unknown"

    def test_an_unreadable_figure_outranks_a_poor_score(self):
        data = {
            "summary": {"error_count": 3},
            "resource_metrics": {"cpu_usage": {"average": 50.0, "peak": None}},
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["performance_score"] == "unknown"
        # The errors themselves are not hidden.
        cards = MetricsDataLoader.get_stat_cards(data)
        card = {c["title"]: c for c in cards}
        assert card["Error Count"]["value"] == 3
        assert card["Error Count"]["color"] == "red"

    def test_the_score_does_not_read_the_timing_values(self):
        # Guard: a timing value only ever gave a bottleneck, never a score.
        data = {
            "summary": {"error_count": 0},
            "timing_metrics": {"setup": None, "build": True, "slow_duration": 25.0},
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["performance_score"] == "excellent"
        assert [b["operation"] for b in insights["bottlenecks"]] == ["slow"]

    def test_the_insights_read_a_missing_key_as_no_alert_and_no_error(self):
        # Guard: a missing key is not unreadable, and reads as it always did.
        data = {
            "summary": {"successful_experiments": 3},
            "resource_metrics": {
                "cpu_usage": {"average": 50.0},
                "memory_usage": {"peak": 60.0},
            },
        }
        insights = MetricsDataLoader.get_performance_insights(data)
        assert insights["alerts"] == []
        assert insights["performance_score"] == "excellent"

    @pytest.mark.parametrize("summary", [None, [1, 2], [], "summary", 0])
    def test_a_summary_that_is_not_a_mapping_leaves_no_score(self, summary):
        # Read as an empty one, it scored 'excellent'.
        insights = MetricsDataLoader.get_performance_insights({"summary": summary})
        assert insights["performance_score"] == "unknown"
        assert insights["alerts"] == []

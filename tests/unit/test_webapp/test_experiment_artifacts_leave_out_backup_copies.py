"""The webapp lists a test's artifacts once, not the copies its backup holds.

At test teardown a test's storage observer copies its files into a
``backup_<YYYYmmdd>_<HHMMSS>/`` folder inside the test's directory. The
experiment detail's artifact list leaves those copies out, and keeps a test
whose own name merely starts with ``backup_``.
"""

from panther.webapp.services.results import ResultsService

EXPERIMENT = "2026-11-27_09-00-00_probe"


def _write_test_files(directory):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "test_results_20261127_090001.json").write_text("{}")
    (directory / "storage_statistics.json").write_text("{}")


def _artifact_paths(output_dir):
    detail = ResultsService(str(output_dir)).get_experiment_detail(EXPERIMENT)
    return sorted(a["path"] for a in detail["artifacts"])


def test_the_artifact_list_leaves_out_a_backups_copies(tmp_path):
    test_dir = tmp_path / EXPERIMENT / "quic_handshake"
    _write_test_files(test_dir)
    _write_test_files(test_dir / "backup_20261127_090001")

    assert _artifact_paths(tmp_path) == [
        "quic_handshake/storage_statistics.json",
        "quic_handshake/test_results_20261127_090001.json",
    ]


def test_a_test_named_like_a_backup_keeps_its_artifacts(tmp_path):
    _write_test_files(tmp_path / EXPERIMENT / "backup_restore")

    assert _artifact_paths(tmp_path) == [
        "backup_restore/storage_statistics.json",
        "backup_restore/test_results_20261127_090001.json",
    ]

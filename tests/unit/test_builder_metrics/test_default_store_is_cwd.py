"""The builder metrics collector stores into the current working directory.

Without an explicit ``storage_path`` the collector writes to
``.panther-metrics/`` under the directory the command runs in, so a run at the
repository root writes beside the checkout and an installed package never
receives a metrics directory inside its own tree.
"""

import json

from panther.builder_metrics.core import MetricsCollector


def test_default_store_is_under_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    collector = MetricsCollector()

    store = tmp_path / ".panther-metrics"
    assert collector.storage.base_path.resolve() == store.resolve()
    assert store.is_dir()


def test_a_flush_lands_in_the_working_directory_store(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    collector = MetricsCollector()

    collector.record("artifact.dist_mb", 1.5)
    run_id = collector.flush("builder")

    files = list((tmp_path / ".panther-metrics").glob("*.jsonl"))
    assert len(files) == 1
    records = [json.loads(line) for line in files[0].read_text().splitlines()]
    assert [(r["run_id"], r["type"], r["metrics"]) for r in records] == [
        (run_id, "builder", {"artifact.dist_mb": 1.5})
    ]


def test_an_explicit_store_is_kept(tmp_path, monkeypatch):
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    explicit = tmp_path / "elsewhere"

    collector = MetricsCollector(storage_path=explicit)

    assert collector.storage.base_path == explicit
    assert not (workdir / ".panther-metrics").exists()

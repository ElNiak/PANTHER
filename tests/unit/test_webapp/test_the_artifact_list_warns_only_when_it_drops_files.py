"""The experiment detail's artifact list warns only when its cap left a file out.

The list holds at most 500 artifact files. An experiment with exactly 500 is
listed whole, with no warning; one with more is cut at 500, with a warning
that the listing was capped.
"""

import logging

import pytest

from panther.webapp.services.results import ResultsService

EXPERIMENT = "2026-11-27_09-00-00_probe"
CAP = 500


def _artifacts(tmp_path, count):
    test_dir = tmp_path / EXPERIMENT / "quic_handshake"
    test_dir.mkdir(parents=True)
    for index in range(count):
        (test_dir / f"trace_{index:04d}.json").write_text("{}")
    detail = ResultsService(str(tmp_path)).get_experiment_detail(EXPERIMENT)
    return detail["artifacts"]


@pytest.fixture
def service_log(caplog):
    """Capture the results service's own log records, whatever propagates."""
    service_logger = logging.getLogger(ResultsService.__module__)
    service_logger.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.WARNING)
    yield caplog
    service_logger.removeHandler(caplog.handler)


def _cap_warnings(caplog):
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "capped at" in record.getMessage()
    ]


@pytest.mark.parametrize(
    "count, listed, warned",
    [(CAP, CAP, False), (CAP + 1, CAP, True)],
    ids=["exactly-the-cap", "one-over-the-cap"],
)
def test_the_artifact_list_warns_only_when_a_file_is_left_out(
    tmp_path, service_log, count, listed, warned
):
    artifacts = _artifacts(tmp_path, count)

    assert len(artifacts) == listed
    assert bool(_cap_warnings(service_log)) is warned

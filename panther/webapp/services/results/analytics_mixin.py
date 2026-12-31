"""AnalyticsMixin — summary, metrics, and aggregation for ResultsService.

Provides methods for computing experiment summaries (via StatusCollector),
loading an experiment's metrics (via MetricsDataLoader), and extracting
aggregate pass/fail statistics.
"""

import logging
import os
from pathlib import Path
from typing import Any, Optional

from panther.core.reporting.path_guard import PathState, is_unchanged, path_state

logger = logging.getLogger(__name__)


def _folder_identity(folder: str) -> Optional[tuple[int, int]]:
    """Return what tells a folder from every other, by whatever path it is met."""
    try:
        found = os.stat(folder)
    except (OSError, ValueError):
        return None
    return found.st_dev, found.st_ino


def _files_state(experiment_path: str) -> dict[str, PathState]:
    """Return the state of every file and folder below an experiment's folder.

    ``StatusCollector`` reads logs, metrics and test results all over that tree,
    and enters a test folder that is a link, so a link to a folder is followed
    as well. Each folder is looked through once, whatever links lead to it, and
    one around the experiment's folder never, so a link back comes to an end.

    Args:
        experiment_path: The experiment's folder.

    Returns:
        ``path_state`` of each path. A folder that cannot be listed adds none.
    """
    found: dict[str, PathState] = {}
    # Both spellings: the experiment's folder can be a link itself.
    spellings = os.path.abspath(experiment_path), os.path.realpath(experiment_path)
    seen = {_folder_identity(str(p)) for s in spellings for p in Path(s).parents}
    waiting = [experiment_path]
    while waiting:
        folder = waiting.pop()
        identity = _folder_identity(folder)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    found[entry.path] = path_state(entry.path)
                    is_link = entry.is_symlink()
                    # isdir: entry.is_dir raises for a link into a locked folder.
                    if os.path.isdir(entry.path) if is_link else entry.is_dir():
                        waiting.append(entry.path)
        except OSError:
            logger.debug("Could not list %s", ascii(folder))
    return found


class AnalyticsMixin:
    """Mixin providing analytics and metrics methods for ResultsService."""

    def _look_once(self, experiment_path: str) -> None:
        """Look at an experiment's files for all that a page now shows of it."""
        files = _files_state(experiment_path)
        if experiment_path in self._summary_cache:
            kept_files = self._summary_cache[experiment_path][2]
            if kept_files == files:
                files = kept_files  # Not an equal second one beside it.
        self._window_files[experiment_path] = files

    def get_experiment_summary(self, experiment_path: str) -> Optional[dict]:
        """Compute or retrieve a cached experiment summary via StatusCollector.

        Delegates to ``StatusCollector`` (PANTHER's core reporting
        aggregator that walks an experiment's output tree and builds an
        ``ExperimentSummary`` dataclass).  The resulting dict is cached
        in memory so that repeated calls for the same experiment path do
        not trigger re-parsing, until a file or folder below that path
        appears, goes or changes, as they do while the experiment runs.
        Each call looks at all of them once, and opens none if the cached
        summary still holds.

        After ``get_experiment_detail``, which looks at them for all that a
        page shows of the experiment, the calls look only at those that could
        not be read: they give one summary, unless one of these changes, goes
        or is repaired, until the next detail or the next list of experiments.

        Args:
            experiment_path: Filesystem path to the experiment directory.

        Returns:
            The summary as a dict (from ``ExperimentSummary.to_dict()``),
            or ``None`` if summary collection fails.
        """
        # Taken before a collection: a file that changes meanwhile is read again.
        files = self._window_files.get(experiment_path)
        if files is None:
            files = _files_state(experiment_path)
        if experiment_path in self._summary_cache:
            summary, unread, kept_files = self._summary_cache[experiment_path]
            if is_unchanged(unread) and kept_files == files:
                logger.debug("Returning cached summary for %s", experiment_path)
                self._summary_unread[experiment_path] = unread
                return summary

        from panther.core.reporting.status_collector import StatusCollector

        collector = StatusCollector(Path(experiment_path))
        # Set before the collection, which can raise after it met one.
        unread = self._summary_unread[experiment_path] = collector.paths.unread
        try:
            summary = collector.collect_experiment_summary()
            result = summary.to_dict()
            self._summary_cache[experiment_path] = (result, unread, files)
            return result
        except Exception as e:
            # ascii(): a log handler could not write a name that is not valid UTF-8.
            logger.warning(
                "Failed to collect experiment summary of %s: %s",
                ascii(experiment_path),
                e,
            )
            return None

    def get_test_results(self, experiment_path: str) -> list[dict]:
        """Extract per-test pass/fail/duration records, ready for charting.

        Args:
            experiment_path: Filesystem path to the experiment directory.

        Returns:
            A list of result dicts as stored in the summary's
            ``tests.results`` array.  Returns an empty list if no
            summary is available.
        """
        summary = self.get_experiment_summary(experiment_path)
        if not summary:
            return []
        tests_info = summary.get("tests", {})
        return tests_info.get("results", [])

    def get_service_health(self, experiment_path: str) -> list[dict]:
        """Extract per-service health summaries from the experiment summary.

        Args:
            experiment_path: Filesystem path to the experiment directory.

        Returns:
            A list of service health dicts as stored in the summary's
            ``services`` array.  Returns an empty list if no summary is
            available.
        """
        summary = self.get_experiment_summary(experiment_path)
        if not summary:
            return []
        return summary.get("services", [])

    def get_metrics_data(self, experiment_path: str) -> Optional[dict[str, Any]]:
        """Load raw metrics data via PANTHER's ``MetricsDataLoader``.

        Returns the metrics dict in whatever structure the
        ``MetricsDataLoader`` produces, preserving all original fields for
        detailed inspection; ``MetricsDataLoader.get_timeseries`` turns it
        into the Metrics tab's chart series.

        Args:
            experiment_path: Filesystem path to the experiment directory.

        Returns:
            The parsed metrics dict, or ``None`` if no metrics were
            collected for this experiment or its file cannot be read;
            ``get_metrics_error`` tells the two apart.
        """
        from panther.core.metrics import MetricsDataLoader
        from panther.core.metrics.data_loader import unreadable_file_text

        exp_dir = Path(experiment_path)
        loader = MetricsDataLoader(output_dir=exp_dir.parent)
        data, _ = loader.load_metrics(experiment_dir=exp_dir)
        self._metrics_errors[experiment_path] = (
            None
            if loader.load_error is None
            else unreadable_file_text(exp_dir, loader.load_error)
        )
        return data

    def get_metrics_error(self, experiment_path: str) -> Optional[str]:
        """Say why the last ``get_metrics_data`` could not read the metrics.

        Args:
            experiment_path: The path that ``get_metrics_data`` was given.

        Returns:
            The path of the experiment's ``metrics.json`` and the reason, or
            ``None`` if the file was read or there is none.
        """
        return self._metrics_errors.get(experiment_path)

    def get_aggregate_stats(self, experiment_path: str) -> dict:
        """Return aggregate pass/fail statistics for an experiment.

        Args:
            experiment_path: Filesystem path to the experiment directory.

        Returns:
            A dict with keys ``total`` (int), ``passed`` (int),
            ``failed`` (int), ``success_rate`` (float, a percentage, 0--100), and
            ``duration`` (float seconds or ``None``).  Returns zeroed
            stats if no summary is available.
        """
        summary = self.get_experiment_summary(experiment_path)
        if not summary:
            return {
                "total": 0,
                "passed": 0,
                "failed": 0,
                "success_rate": 0.0,
                "duration": None,
            }

        tests = summary.get("tests", {})
        return {
            "total": tests.get("total", 0),
            "passed": tests.get("passed", 0),
            "failed": tests.get("failed", 0),
            "success_rate": tests.get("success_rate", 0.0),
            "duration": summary.get("duration_seconds"),
        }

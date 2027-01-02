"""ResultsService -- browsing, analysis, and charting of experiment results.

This module provides read-only access to the output artifacts produced by
completed PANTHER experiments.  It scans the filesystem-based output
directory, parses structured summary files (``experiment_summary.json``),
reads per-test event logs (``events.jsonl``), and loads raw metrics data
through PANTHER's ``MetricsDataLoader``, whose ``get_timeseries`` builds the
Metrics tab's chart series.

Output directory structure (produced by PANTHER's reporting subsystem):
    ::

        outputs/
          <YYYY-MM-DD_HH-MM-SS[_name]>/        # one experiment run
            experiment_summary.json             # machine-readable summary
            experiment_events.log               # top-level event stream
            EXPERIMENT_REPORT.md                # human-readable report
            FAILED                              # a file made by hand only, with
                                                # any content: marks the run as
                                                # failed
            metrics/                            # metrics.json, plus CSV files
                                                # when metrics.export_format is csv
            <test_name>/                        # one test case
              test_config.yaml                  # frozen config snapshot
              test.log                          # combined log
              events.jsonl                      # structured event stream
              error_events.jsonl                # error-only subset
              logs/
                <service_name>/                 # one service (IUT / tester)
                  <phase>/                      # execution phase
                    stdout.log
                    stderr.log
                    compilation_status.txt
              analysis/                         # post-run analysis JSONs
          <other folder>/                       # such as ivy-iut-<id>/
            <YYYY-MM-DD_HH-MM-SS[_name]>/       # one run, laid out as above

All public methods return plain Python dicts/lists that can be directly
serialised to JSON for the NiceGUI frontend.  This module and
``TestDataMixin`` read the logs, the event logs, the markdown report and
``compilation_status.txt`` through ``FileUtils.read_text_bounded`` to cap
memory usage.  They read ``experiment_summary.json`` and the ``analysis/``
files whole, and so do ``StatusCollector`` and ``MetricsDataLoader`` with the
files they read, ``metrics.json`` among them, except that ``StatusCollector``
reads ``experiment.log`` a line at a time.

Each folder and file is looked at under a guard of its own, a ``PathGuard``, so
one that cannot be read costs only itself; ``unread_paths`` names it.
"""

import itertools
import json
import logging
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Optional

from panther.core.reporting.path_guard import PathGuard, PathState, is_unchanged
from panther.core.utils.file_utils import FileOperationError, FileUtils
from panther.webapp.services.results.analytics_mixin import AnalyticsMixin
from panther.webapp.services.results.test_data_mixin import (
    TestDataMixin,
    shown_number,
    shown_text,
)

logger = logging.getLogger(__name__)

# The folder a test's storage observer writes its backup into, inside the test's
# directory: its files are copies of the test's own.
_BACKUP_FOLDER = re.compile(r"backup_\d{8}_\d{6}")

# The statuses worked out from the logs, kept for as long as the process lives,
# since working one out reads all of a run's logs and each page load makes a
# new ResultsService. Each is kept until the report's size or one of its times
# changes, or those of a file or folder that the reading could not use: the
# report's path -> its size, its modification time and its change time, both in
# nanoseconds, the status, and the unread paths, each with the same three. A
# repair with chmod or chown moves only the change time.
_KeptStatus = tuple[int, int, int, str, dict[Path, PathState]]
_worked_out_statuses: dict[str, _KeptStatus] = {}


class ResultsService(TestDataMixin, AnalyticsMixin):
    """Read-only service for browsing, summarising, and charting experiment results.

    ResultsService scans the filesystem-based output directory produced by
    PANTHER's reporting subsystem (``panther.core.reporting``,
    ``panther.core.outputs``) and exposes its contents through a set of
    methods that return plain Python dicts and lists suitable for direct JSON
    serialisation to the NiceGUI frontend.

    The service delegates heavy analysis work to
    ``StatusCollector`` (PANTHER's core report aggregator) and caches
    ``ExperimentSummary`` objects in memory to avoid re-parsing on
    repeated accesses within the same page view, for as long as no file
    or folder of the experiment changes.  ``get_experiment_detail`` looks
    for such a change once for all that a page then shows of the
    experiment.

    Output directory conventions:
        Each experiment run produces a timestamped directory under
        ``outputs/`` named ``YYYY-MM-DD_HH-MM-SS[_name]``, or one level
        inside another folder there, such as an ``ivy_iut_test`` output root
        ``ivy-iut-<id>/``.  Inside, each test case gets its own subdirectory
        containing logs, events, analysis results, and artifacts (pcap files,
        JSON reports, etc.).  See the module docstring for the full directory
        tree layout.

    Attributes:
        output_dir: ``Path`` to the root outputs directory.

    Example::

        svc = ResultsService("outputs")
        for exp in svc.list_experiments():
            detail = svc.get_experiment_detail(exp["name"])
            print(detail["status"], detail["test_count"])
    """

    def __init__(self, output_dir: str = "outputs"):
        """Create a ResultsService pointing at the given output root.

        Args:
            output_dir: Filesystem path to the directory that contains
                experiment result subdirectories.  Defaults to ``"outputs"``
                (relative to the working directory).
        """
        self.output_dir = Path(output_dir)
        # The summaries, by run, each with what its reading could not use and
        # the state of the run's files before that reading.
        self._summary_cache: dict[
            str, tuple[dict, dict[Path, PathState], dict[str, PathState]]
        ] = {}
        # The state of a run's files when its detail was last asked for, by run:
        # what the page shows of the run after it goes by this one look.
        self._window_files: dict[str, dict[str, PathState]] = {}
        # What unread_paths names of a run's summary: the same paths, for as
        # long as a list or a window goes by that summary.
        self._summary_unread: dict[str, dict[Path, PathState]] = {}
        # Why a run's metrics could not be read, None if they could, by run.
        self._metrics_errors: dict[str, Optional[str]] = {}
        # The kept status this object's summary of a run belongs to, by report.
        self._status_entries: dict[str, _KeptStatus] = {}
        # What this object's own readers could not read since the last scan or,
        # for a run or a test, since its detail was last asked for.
        self._paths = PathGuard()
        logger.debug("ResultsService initialized with output_dir: %s", self.output_dir)

    def unread_paths(self, folder: Optional[str] = None) -> list[str]:
        """Name the files and folders that could not be read, or only in part.

        Covers what this object's readers met since the last
        ``list_experiments`` or ``count_experiments`` and, for a run, since its
        detail was last asked for. For a test it covers what the test's own
        readers met since its detail was last asked for, and what the run's
        summary met in its folder. A folder that may not be entered stands for
        everything in it, and a path that is missing is not named.

        Args:
            folder: The folder to look in, such as a run's or a test's path;
                the output directory by default.

        Returns:
            The paths relative to the folder, sorted, as text the page can
            show. The folder itself, or one around it, is named whole.
        """
        root = Path(os.path.abspath(self.output_dir if folder is None else folder))
        found = set(self._paths.unread).union(*self._summary_unread.values())
        names = set()
        # abspath: a kept status can come from another spelling of the folder
        for path in {Path(os.path.abspath(p)) for p in found}:
            if path == root or path in root.parents:
                names.add(shown_text(path))
            elif root in path.parents:
                names.add(shown_text(path.relative_to(root)))
        return sorted(names)

    def count_experiments(self) -> int:
        """Return the number of experiment result directories.

        Counts the rows ``list_experiments`` gives, but works out no status,
        so it reads no log.

        Returns:
            Integer count of experiment directories found under
            ``output_dir``.
        """
        return len(self._experiment_rows())

    def list_experiments(self) -> list[dict[str, Any]]:
        """List the experiment folders of the output directory, newest first.

        Scans the top-level children of ``output_dir`` and keeps only the
        experiment folders, by
        ``panther.core.metrics.data_loader.is_experiment_dir_name``, the rule
        the ``panther metrics`` commands use. Inside every other folder but a
        dot folder, for example an ``ivy_iut_test`` output root
        ``ivy-iut-<id>/``, the experiment folders one level down are listed
        too, each named ``<folder>/<run>``. Files, dot folders and the other
        folders themselves are skipped, for example ``ivy-iut-<id>/``,
        ``metrics/`` and a ``<name>.bak`` copy. Rows are sorted by the
        experiment folder's own name, whatever folder holds it.

        A link to a folder is followed, so a run reached under two names is
        listed under each. The runs of a folder whose name is not valid UTF-8
        are left out, with a warning: the page could not show their names.

        An experiment folder that cannot be entered is left out, with a warning
        naming it, and the scan goes on with the next folder. An output
        directory that cannot be listed or entered, or that lies in a folder that
        cannot be entered, gives an empty list, with one warning.

        A status worked out from a run's logs is kept for as long as the
        process lives, one that could not be worked out included, until the
        report's size or one of its times changes: its modification time or its
        change time, which chmod and chown move too. The same change to a file
        or folder that could not be read, or only in part, has the logs read
        again too, so a repaired one counts. Another log changed on its own
        does not change the status.

        Returns:
            list[dict[str, Any]]: One dictionary per experiment, with the keys:

            - ``date`` -- the first ten characters of the experiment folder's
              own name, its date-shaped ``YYYY-MM-DD`` prefix (the rule checks
              the shape, so a hand-made name may carry a date that does not
              exist).
            - ``name`` -- the directory's path relative to ``output_dir``, the
              name ``get_experiment_detail`` takes.
            - ``path`` -- absolute string path to the directory.
            - ``test_count`` -- number of test subdirectories detected.
            - ``status`` -- ``"failed"`` if the folder holds a file named
              ``FAILED``, in capitals also on a disk that ignores case, which
              PANTHER never writes: making one marks the run as failed by
              hand. Else the status text of the run's summary
              file (PANTHER writes ``"completed"``, ``"failed"``,
              ``"interrupted"``, ``"timeout"`` or ``"unknown"``), with
              ``"completed"`` for a summary without a status and
              ``"unknown"`` for one that is not text. Without a usable
              summary, one of those five worked out from the run's logs if
              the run has its report, and ``"unknown"`` if it has none, as it
              may still be going.
        """
        experiments = self._experiment_rows()
        for row in experiments:
            if row["status"] is None:
                row["status"] = self._status_from_logs(Path(row["path"]))
        return experiments

    def _experiment_rows(self) -> list[dict[str, Any]]:
        """Build the ``list_experiments`` rows, reading no log.

        A status that only the run's logs can tell is ``None``.
        """
        from panther.core.metrics.data_loader import is_experiment_dir_name

        experiments = []
        self._paths.unread.clear()
        self._summary_unread.clear()
        self._window_files.clear()
        if not self._paths.look_at(self.output_dir):
            if self._paths.unread:
                logger.warning(
                    "Error scanning output directory: %s may not be looked at",
                    self.output_dir,
                )
            return []
        try:
            entries = sorted(self.output_dir.iterdir(), reverse=True)
            # Raises for a directory that can be listed but not entered, which
            # would otherwise cost one warning per entry.
            os.stat(os.path.join(self.output_dir, os.curdir))
            for exp_dir in entries:
                try:
                    if is_experiment_dir_name(exp_dir.name):
                        # Raises for a run that cannot be entered, as in
                        # _nested_run_rows; is_dir() may answer False there.
                        os.stat(os.path.join(exp_dir, os.curdir))
                        experiments.append(self._experiment_row(exp_dir.name, exp_dir))
                    elif not exp_dir.name.startswith(".") and stat.S_ISDIR(
                        os.stat(exp_dir).st_mode
                    ):
                        experiments.extend(self._nested_run_rows(exp_dir))
                except (FileNotFoundError, NotADirectoryError):
                    continue  # A file or a link to nothing is not a run.
                except OSError as e:
                    # ascii(): a log handler could not write a name that is not
                    # valid UTF-8.
                    logger.warning("Leaving out %s: %s", ascii(str(exp_dir)), e)
                    self._paths.could_not_read(exp_dir, e)
        except OSError as e:
            logger.warning("Error scanning output directory: %s", e)
            self._paths.could_not_read(self.output_dir, e)

        # Newest first, by the experiment folder's own name.
        experiments.sort(
            key=lambda row: (Path(row["path"]).name, row["name"]), reverse=True
        )
        logger.debug(
            "Found %d experiment directories in %s", len(experiments), self.output_dir
        )
        return experiments

    def _experiment_row(self, name: str, exp_dir: Path) -> dict[str, Any]:
        """Build the ``_experiment_rows`` row of one experiment folder."""
        # The recogniser guarantees a date-shaped YYYY-MM-DD prefix; it
        # checks the digits' shape, not that the date exists.
        date_part = exp_dir.name[:10]
        return {
            "date": date_part,
            "name": name,
            "path": str(exp_dir),
            "test_count": self._count_tests(exp_dir),
            "status": self._recorded_status(
                exp_dir, self._load_experiment_summary_json(exp_dir)
            ),
        }

    def _nested_run_rows(self, folder: Path) -> list[dict[str, Any]]:
        """Build the rows of the experiment folders directly inside a folder.

        The runs of a folder that cannot be listed or entered, or whose name is
        not valid UTF-8, are left out, and so is a run that cannot be entered,
        each with one warning, so that none of them ends the scan of the output
        directory.
        """
        from panther.core.metrics.data_loader import is_experiment_dir_name

        # The two warnings about the folder print it with ascii(): a log handler
        # could not write a name that is not valid UTF-8.
        try:
            run_names = [n for n in os.listdir(folder) if is_experiment_dir_name(n)]
            # Raises for a folder that can be listed but not entered, which
            # would otherwise cost one warning per run.
            os.stat(os.path.join(folder, os.curdir))
        except OSError as e:
            logger.warning(
                "Error scanning %s for nested runs: %s", ascii(str(folder)), e
            )
            self._paths.could_not_read(folder, e)
            return []
        if not run_names:
            return []

        try:
            folder.name.encode("utf-8")
        except UnicodeEncodeError:
            logger.warning(
                "Leaving out the runs of %s: its name is not valid UTF-8",
                ascii(folder.name),
            )
            return []

        rows = []
        for run_name in run_names:
            run = folder / run_name
            try:
                # Raises for a run that cannot be entered, whose status could
                # not be read: there Path.exists() raises in older Python
                # versions and answers False in newer ones.
                os.stat(os.path.join(run, os.curdir))
                rows.append(self._experiment_row(f"{folder.name}/{run_name}", run))
            except (FileNotFoundError, NotADirectoryError):
                continue  # A file or a link to nothing is not a run.
            except OSError as e:
                logger.warning("Leaving out nested run %s: %s", run, e)
                self._paths.could_not_read(run, e)
        return rows

    def get_experiment_detail(self, name: str) -> Optional[dict[str, Any]]:
        """Return enriched detail for one experiment by its ``list_experiments`` name.

        Loads the machine-readable ``experiment_summary.json`` (produced by
        PANTHER's ``ExperimentSummary.to_dict()``) when available, and falls
        back to on-the-fly computation via ``StatusCollector`` otherwise.
        The result is augmented with log content, report markdown, and a
        list of downloadable artifacts.  The status is the one
        ``list_experiments`` gives.  A log or a report that cannot be read is
        left out, with a warning, and a test total that is not a number gives
        way to the number of test folders.  ``unread_paths`` starts afresh for
        the experiment.  Its files are looked at once here, for the figures
        asked for after it: they come from one reading, and so does the summary
        here if it is worked out from the logs, also while an experiment runs
        whose files can all be read.

        Args:
            name: The experiment directory's path relative to ``output_dir``,
                as ``list_experiments`` names it (e.g.
                ``"2025-03-10_14-30-00_quic_test"``, or
                ``"ivy-iut-0a1b2c3d/2025-03-10_14-30-00"`` for a nested run).

        Returns:
            A dict with keys ``date``, ``name``, ``path``, ``test_count``,
            ``status``, ``core_summary``, ``log_content``,
            ``report_content``, and ``artifacts``.  Returns ``None`` if no
            experiment with that name exists.
        """
        logger.debug("Fetching detail for experiment: %s", name)
        exp_path = self.output_dir / name
        self._paths.forget(exp_path)
        self._summary_unread.pop(str(exp_path), None)
        self._window_files.pop(str(exp_path), None)
        if not self._paths.is_folder(exp_path):
            logger.debug("Experiment not found: %s", name)
            return None
        self._look_once(str(exp_path))

        # A nested run's date is in its own folder name, the last part.
        date_part = Path(name).name[:10]
        summary_data = self._load_experiment_summary_json(exp_path)
        status = self._recorded_status(exp_path, summary_data)
        if status is None:
            status = self._status_from_logs(exp_path)
        detail: dict[str, Any] = {
            "date": date_part,
            "name": name,
            "path": str(exp_path),
            "test_count": self._count_tests(exp_path),
            "status": status,
        }

        # Enrich with core ExperimentSummary data when available
        if summary_data:
            detail["core_summary"] = summary_data
            tests_info = summary_data.get("tests", {})
            if isinstance(tests_info, dict):
                total = shown_number(tests_info.get("total"))
                if total is not None:
                    detail["test_count"] = total

        if not summary_data:
            # Fallback: compute summary on-the-fly from logs/outputs
            computed = self.get_experiment_summary(str(exp_path))
            if computed:
                detail["core_summary"] = computed
                tests_info = computed.get("tests", {})
                if isinstance(tests_info, dict):
                    detail["test_count"] = tests_info.get("total", detail["test_count"])

        detail["log_content"] = self._read_log(exp_path)
        detail["report_content"] = self._read_report(exp_path)
        detail["artifacts"] = self._list_artifacts(exp_path)
        return detail

    def _count_tests(self, exp_dir: Path) -> int:
        """Count test subdirectories (contain test_config.yaml or test.log)."""
        try:
            return len(self._test_folders(exp_dir))
        except OSError as e:
            logger.warning("Error counting tests in %s: %s", exp_dir, e)
            return 0

    def _recorded_status(self, exp_dir: Path, summary: Optional[dict]) -> Optional[str]:
        """Return the status a run's files record, ``None`` if its logs must tell.

        ``list_experiments`` says how a status is found.
        """
        if self._is_marked_failed(exp_dir):
            return "failed"
        if summary:
            status = summary.get("status", "completed")
            return shown_text(status) if isinstance(status, str) else "unknown"
        return "unknown" if self._report_file(exp_dir) is None else None

    def _is_marked_failed(self, exp_dir: Path) -> bool:
        """Say whether the run's folder holds a file named exactly ``FAILED``."""
        if not self._paths.is_file(exp_dir / "FAILED"):
            return False
        try:
            # On a disk that ignores case, a file "failed" answers to it too.
            return "FAILED" in os.listdir(exp_dir)
        except OSError:
            return True  # The folder can be entered, but not listed.

    def _report_file(self, exp_dir: Path) -> Optional[Path]:
        """Return the report of a run, or ``None`` if it has none."""
        for name in ["EXPERIMENT_REPORT.md", "report.md"]:
            if self._paths.look_at(exp_dir / name):
                return exp_dir / name
        return None

    def _status_from_logs(self, exp_dir: Path) -> str:
        """Return the status the logs of a run with a report tell.

        ``list_experiments`` says for how long it is kept.
        """
        try:
            report = self._report_file(exp_dir)
            if report is None:
                return "unknown"
            found = report.stat()
        except OSError as e:
            logger.debug("Could not look at the report of %s: %s", exp_dir, e)
            return "unknown"
        path = os.path.abspath(report)
        state = (found.st_size, found.st_mtime_ns, found.st_ctime_ns)
        kept = _worked_out_statuses.get(path)
        fresh = kept is not None and kept[:3] == state and is_unchanged(kept[4])
        if not fresh or self._status_entries.get(path) is not kept:
            # This object may still hold the summary of the run's former report,
            # also when another page has read the logs since.
            self._summary_cache.pop(str(exp_dir), None)
        if not fresh:
            computed = self.get_experiment_summary(str(exp_dir))
            status = computed["status"] if computed else "unknown"
            unread = self._summary_unread.get(str(exp_dir), {})
            kept = _worked_out_statuses[path] = (*state, status, unread)
        self._status_entries[path] = kept
        self._summary_unread[str(exp_dir)] = kept[4]
        return kept[3]

    def _load_experiment_summary_json(self, exp_dir: Path) -> Optional[dict]:
        """Load experiment_summary.json (core ExperimentSummary.to_dict() output).

        The file is read as UTF-8, with or without a byte-order mark, whatever
        the host's encoding. A summary that cannot be read, is not UTF-8, is
        not JSON, holds an integer too long to parse, is nested too deeply to
        parse or is not a JSON object counts as no summary, and a debug line
        names the file.
        """
        summary_json = exp_dir / "experiment_summary.json"
        if self._paths.look_at(summary_json):
            try:
                summary = json.loads(summary_json.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, RecursionError) as e:
                # ValueError covers json.JSONDecodeError, UnicodeDecodeError and
                # an integer too long to parse
                logger.debug("Could not load %s: %s", summary_json, e)
                self._paths.could_not_read(summary_json, e)
                return None
            if isinstance(summary, dict):
                return summary
            logger.debug(
                "%s holds %s, not an object", summary_json, type(summary).__name__
            )
            self._paths.could_not_read(summary_json)
        return None

    def read_log_lines(self, exp_path: str, tail: int = 1000) -> list[str]:
        """Read the experiment's main log file and return the last *tail* lines.

        Searches for ``experiment.log``, then any ``*.log``, then
        ``logs/*.log`` under the experiment directory.  Uses
        ``FileUtils.read_text_bounded`` to cap memory usage on very large
        log files.

        Args:
            exp_path: Filesystem path to the experiment directory.
            tail: Maximum number of lines to return from the end of the
                file.

        Returns:
            A list of log line strings (without trailing newlines).
            Returns an empty list if no log file is found, or if none can be
            read. Each file is tried once; one that cannot be read gives a
            warning, unless ``unread_paths`` names it already, and one that
            is missing is passed over.
        """
        exp_dir = Path(exp_path)
        tried = set()
        for pattern in ["experiment.log", "*.log", "logs/*.log"]:
            try:
                logs = list(exp_dir.glob(pattern))
            except OSError:
                continue  # The folder went away while it was listed.
            for log in logs:
                if log in tried:
                    continue
                tried.add(log)
                try:
                    os.stat(log)
                    lines = FileUtils.read_text_bounded(log).splitlines()
                    return lines[-tail:]
                except (FileNotFoundError, NotADirectoryError):
                    continue  # A link to nothing, or gone since
                except (OSError, FileOperationError) as e:
                    if self._paths.could_not_read(log, e):
                        logger.warning("Error reading log file %s: %s", log, e)
        return []

    def _read_log(self, exp_dir: Path) -> Optional[str]:
        """Read the main log file if it exists."""
        lines = self.read_log_lines(str(exp_dir), tail=500)
        return "\n".join(lines) if lines else None

    def _read_report(self, exp_dir: Path) -> Optional[str]:
        """Read the report markdown if it exists."""
        for name in ["EXPERIMENT_REPORT.md", "report.md", "README.md", "summary.md"]:
            report = exp_dir / name
            if self._paths.look_at(report):
                try:
                    return FileUtils.read_text_bounded(report)
                except (OSError, FileOperationError) as e:
                    logger.warning("Error reading report %s: %s", report, e)
                    self._paths.could_not_read(report, e)
        return None

    def _artifact_files(self, exp_dir: Path) -> Iterator[Path]:
        """Find the artifact files of a run, folder by folder.

        Not ``rglob``: in Python 3.10 it ends, with no error, at the first link
        into a folder that may not be entered.
        """
        artifact_exts = {".pcap", ".json", ".csv", ".yaml", ".yml", ".log"}
        for folder, subfolders, names in os.walk(
            exp_dir, onerror=lambda e: self._paths.could_not_read(e.filename, e)
        ):
            subfolders[:] = [
                name for name in subfolders if not _BACKUP_FOLDER.fullmatch(name)
            ]
            for name in names:
                path = Path(folder, name)
                if path.suffix in artifact_exts and self._paths.is_file(path):
                    yield path

    _MAX_ARTIFACT_FILES = 500

    def _list_artifacts(self, exp_dir: Path) -> list[dict[str, str]]:
        """List downloadable artifacts organized by test directory.

        Caps results at ``_MAX_ARTIFACT_FILES`` to avoid excessive memory
        use on large experiment outputs, with a warning only when a file was
        left out. Leaves out the copies a storage observer's backup holds
        (files under a ``backup_<date>_<time>`` folder).
        """
        artifacts = []
        # One file more than the cap is taken, so a full listing is told apart
        # from a cut one.
        matching = self._artifact_files(exp_dir)
        found = list(itertools.islice(matching, self._MAX_ARTIFACT_FILES + 1))
        for f in found[: self._MAX_ARTIFACT_FILES]:
            try:
                rel = f.relative_to(exp_dir)
                test_name = rel.parts[0] if len(rel.parts) > 1 else ""
            except ValueError:
                rel = Path(f.name)
                test_name = ""
            artifacts.append({"name": f.name, "path": str(rel), "test_name": test_name})
        if len(found) > self._MAX_ARTIFACT_FILES:
            logger.warning(
                "Artifact listing for %s capped at %d files",
                exp_dir,
                self._MAX_ARTIFACT_FILES,
            )
        return artifacts

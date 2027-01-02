"""TestDataMixin — per-test data access for ResultsService.

Provides methods for listing tests, retrieving test detail, parsing
event logs, reading service logs, and loading analysis results.

Each folder and file is looked at under the guard of ``ResultsService``'s
``_paths``, which keeps those that cannot be read.
"""

import codecs
import json
import logging
import math
import os
import stat
from pathlib import Path
from typing import Any, Optional

from panther.core.utils.file_utils import FileOperationError, FileUtils

logger = logging.getLogger(__name__)


def shown_text(value: Any) -> str:
    """Return a value read from a result file as text the page can show.

    Args:
        value: The value, of any type JSON can hold.

    Returns:
        A text as it is, an empty text for ``None``, and ``str(value)`` for
        any other value.  A lone surrogate, which JSON can spell with an
        escape and UTF-8 cannot hold, becomes ``?``: the page could not be
        sent to the browser with it.  A value nested too deeply for ``str``
        gives a text that says so.
    """
    if value is None:
        return ""
    try:
        text = str(value)
    except RecursionError:
        # json can read a value that str refuses from further down the stack.
        return "(nested too deeply to show)"
    return text.encode("utf-8", "replace").decode("utf-8")


def shown_number(value: Any) -> Optional[float]:
    """Return a value read from a result file if it is a number to show.

    Args:
        value: The value, of any type JSON can hold.

    Returns:
        Optional[float]: The value itself, or ``None`` for one that is not a number: a
        truth value, NaN, an infinity and an integer too large for a float count as
        none.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


class TestDataMixin:
    """Mixin providing per-test data access methods for ResultsService."""

    def list_tests(self, experiment_path: str) -> list[dict[str, Any]]:
        """Return a per-test summary list for an experiment.

        Reads structured data from ``experiment_summary.json`` when
        available, and falls back to filesystem heuristics (scanning for
        subdirectories that contain ``test_config.yaml`` or ``test.log``),
        also when the summary's test list is malformed: a ``tests`` that is
        not an object, or a ``results`` that is not a list.  An entry that
        is not an object, or whose name is missing, empty or not text, is
        left out.  In the other entries a status that is not text reads
        ``unknown``, a duration that is not a number is ``None``, and an
        error message that is not text is shown as text.
        Each entry is enriched with filesystem-derived flags indicating
        whether events and analysis data are available.  A test whose name
        is too long or leaves the experiment's folder is listed without files.

        Args:
            experiment_path: Filesystem path to the experiment directory.

        Returns:
            list[dict[str, Any]]: One dictionary per test, with the keys ``name``,
            ``status``, ``duration``, ``start_time``, ``end_time``, ``error_message``,
            ``has_events`` (bool), ``has_analysis`` (bool) and ``service_count`` (int).
        """
        exp_dir = Path(experiment_path)
        recorded = self._recorded_tests(self._load_experiment_summary_json(exp_dir))

        results: list[dict[str, Any]] = []
        if recorded is not None:
            for r in recorded:
                test_name = r["name"]
                test_dir = self._test_dir(exp_dir, test_name)
                entry = {
                    "name": test_name,
                    "status": r.get("status", "unknown"),
                    "duration": r.get("duration"),
                    "start_time": r.get("start_time"),
                    "end_time": r.get("end_time"),
                    "error_message": r.get("error_message"),
                    "has_events": False,
                    "has_analysis": False,
                    "service_count": 0,
                }
                if test_dir is not None:
                    entry["has_events"] = self._has_events(test_dir)
                    entry["has_analysis"] = self._has_analysis(test_dir)
                    entry["service_count"] = self._count_services(test_dir)
                results.append(entry)
        else:
            # Fallback: scan filesystem for test directories
            if self._paths.look_at(exp_dir):
                try:
                    dirs = self._test_folders(exp_dir)
                except OSError as e:
                    logger.warning("Error scanning experiment dir %s: %s", exp_dir, e)
                    dirs = []
                for d in dirs:
                    results.append(
                        {
                            "name": d.name,
                            "status": "unknown",
                            "duration": None,
                            "start_time": None,
                            "end_time": None,
                            "error_message": None,
                            "has_events": self._has_events(d),
                            "has_analysis": self._has_analysis(d),
                            "service_count": self._count_services(d),
                        }
                    )
        logger.debug(
            "Listed %d tests for experiment: %s", len(results), experiment_path
        )
        return results

    def _test_folders(self, exp_dir: Path) -> list[Path]:
        """Return the test folders of a run, sorted: those with a known file.

        Raises:
            OSError: If the run's folder cannot be listed.
        """
        with self._paths.reading(exp_dir):
            entries = sorted(exp_dir.iterdir())
        return [
            d
            for d in entries
            if self._paths.is_folder(d)
            and (
                self._paths.look_at(d / "test_config.yaml")
                or self._paths.look_at(d / "test.log")
            )
        ]

    @staticmethod
    def _recorded_tests(summary: Optional[dict]) -> Optional[list[dict[str, Any]]]:
        """Return the summary's test entries that name a test.

        Each field the page shows is made fit to show, see ``_shown_test``.
        Returns ``None`` when there is no summary or its test list is
        malformed, and an empty list when the summary holds no test list.
        """
        if not summary:
            return None
        tests_info = summary.get("tests", {})
        if not isinstance(tests_info, dict):
            return None
        entries = tests_info.get("results", [])
        if not isinstance(entries, list):
            return None
        return [
            TestDataMixin._shown_test(r)
            for r in entries
            if isinstance(r, dict) and isinstance(r.get("name"), str) and r["name"]
        ]

    @staticmethod
    def _shown_test(recorded: dict[str, Any]) -> dict[str, Any]:
        """Return a recorded test whose shown fields have the types PANTHER writes."""
        test = {**recorded, "name": shown_text(recorded["name"])}
        if "status" in test:
            status = test["status"]
            test["status"] = (
                shown_text(status) if isinstance(status, str) else "unknown"
            )
        if "duration" in test:
            test["duration"] = shown_number(test["duration"])
        if test.get("error_message"):
            test["error_message"] = shown_text(test["error_message"])
        return test

    def _test_dir(self, exp_dir: Path, test_name: str) -> Optional[Path]:
        """Return a test's folder, or ``None`` when its name leads to none.

        The name comes from the summary file, which can be edited by hand. One
        that ends outside the experiment's folder is refused, as the file system
        refuses one that is too long. Where it ends is read from the text alone:
        ``..`` takes back the part before it, a link included, and a test's
        folder may itself be a link to a folder elsewhere.
        """
        try:
            inside = os.path.relpath(exp_dir / test_name, exp_dir)
            if Path(inside).parts[:1] == (os.pardir,):
                logger.debug("Test name %r leaves %s", test_name, exp_dir)
                return None
            test_dir = exp_dir / inside
            return test_dir if self._paths.is_folder(test_dir) else None
        except OSError as e:
            logger.debug("No folder for test %r: %s", test_name, e)
            return None

    def _has_events(self, test_dir: Path) -> bool:
        """Check if test_dir/events.jsonl exists."""
        return self._paths.look_at(test_dir / "events.jsonl") is not None

    def _has_analysis(self, test_dir: Path) -> bool:
        """Check if test_dir/analysis/ exists and has files."""
        analysis_dir = test_dir / "analysis"
        if not self._paths.is_folder(analysis_dir):
            return False
        try:
            return any(analysis_dir.iterdir())
        except OSError as e:
            self._paths.could_not_read(analysis_dir, e)
            return False

    def _count_services(self, test_dir: Path) -> int:
        """Count service directories under test_dir/logs/."""
        logs_dir = test_dir / "logs"
        if not self._paths.is_folder(logs_dir):
            return 0
        try:
            return sum(
                1
                for d in logs_dir.iterdir()
                if not d.name.startswith(".") and self._paths.is_folder(d)
            )
        except OSError as e:
            self._paths.could_not_read(logs_dir, e)
            return 0

    def get_test_detail(
        self, experiment_path: str, test_name: str
    ) -> Optional[dict[str, Any]]:
        """Return rich detail for a single test within an experiment.

        Combines data from the experiment summary JSON (if available), the
        service log tree (directory hierarchy under ``logs/``), analysis
        results (JSON files under ``analysis/``), and a list of
        test-level artifacts.

        Args:
            experiment_path: Filesystem path to the experiment directory.
            test_name: Name of the test subdirectory.

        Returns:
            A dict with keys ``info`` (test metadata dict), ``services``
            (list of service log trees), ``analysis`` (dict of analysis
            JSON keyed by filename stem, or ``None``), and ``artifacts``
            (list of ``{name, path}`` dicts).  ``info`` holds the test's
            summary entry with the changes ``list_tests`` describes.  Returns
            ``None`` if the test directory does not exist, or if the name is
            too long or leaves the experiment's folder.
        """
        logger.debug("Fetching test detail: %s/%s", experiment_path, test_name)
        exp_dir = Path(experiment_path)
        test_dir = self._test_dir(exp_dir, test_name)
        if test_dir is None:
            return None
        self._paths.forget(test_dir)

        # Get test result info from summary
        test_info: dict[str, Any] = {"name": test_name}
        summary = self._load_experiment_summary_json(exp_dir)
        for r in self._recorded_tests(summary) or []:
            if r["name"] == test_name:
                test_info.update(r)
                break

        # Service log tree
        services = self._get_service_tree(test_dir)

        analysis = self.get_analysis_results(experiment_path, test_name)

        # Test-level artifacts
        artifact_exts = {".pcap", ".json", ".csv", ".yaml", ".yml", ".log", ".sh"}
        artifacts = []
        try:
            for f in test_dir.iterdir():
                if f.suffix in artifact_exts and self._paths.is_file(f):
                    artifacts.append({"name": f.name, "path": f.name})
        except OSError as e:
            logger.warning("Error listing test artifacts in %s: %s", test_dir, e)
            self._paths.could_not_read(test_dir, e)

        return {
            "info": test_info,
            "services": services,
            "analysis": analysis,
            "artifacts": artifacts,
        }

    def _get_service_tree(self, test_dir: Path) -> list[dict[str, Any]]:
        """Build service log tree for a test directory.

        Returns list of {service_name, phases: [{phase_name, files: [{name, size}]}]}
        """
        logs_dir = test_dir / "logs"
        if not self._paths.is_folder(logs_dir):
            return []

        services = []
        try:
            svc_entries = sorted(logs_dir.iterdir())
        except OSError as e:
            logger.warning("Error reading logs dir %s: %s", logs_dir, e)
            self._paths.could_not_read(logs_dir, e)
            return []
        for svc_dir in svc_entries:
            if svc_dir.name.startswith(".") or not self._paths.is_folder(svc_dir):
                continue
            # Skip non-service directories (docker_* logs are at logs/ root level)
            if svc_dir.name.startswith("docker_") or svc_dir.name.endswith(".log"):
                continue

            phases = []
            try:
                phase_entries = sorted(svc_dir.iterdir())
            except OSError as e:
                self._paths.could_not_read(svc_dir, e)
                phase_entries = []
            for phase_dir in phase_entries:
                if not self._paths.is_folder(phase_dir):
                    continue
                files = []
                try:
                    file_entries = sorted(phase_dir.iterdir())
                except OSError as e:
                    self._paths.could_not_read(phase_dir, e)
                    file_entries = []
                for f in file_entries:
                    found = self._paths.look_at(f)
                    if found and stat.S_ISREG(found.st_mode):
                        try:
                            rel_path = f.relative_to(test_dir)
                        except ValueError:
                            rel_path = f.name
                        files.append(
                            {
                                "name": f.name,
                                "size": found.st_size,
                                "path": str(rel_path),
                            }
                        )
                if files:
                    phases.append({"phase_name": phase_dir.name, "files": files})

            services.append({"service_name": svc_dir.name, "phases": phases})
        return services

    def get_test_events(
        self, experiment_path: str, test_name: str
    ) -> list[dict[str, Any]]:
        """Parse per-test event log files and return normalised event dicts.

        Reads both ``events.jsonl`` (all events) and ``error_events.jsonl``
        (error-only subset) from the test directory.  Event field names are
        normalised (``type`` -> ``event_type``, ``id`` -> ``event_id``) and
        each event is tagged with a ``_source`` field indicating which file
        it came from.  Malformed lines, those that cannot be parsed as a JSON
        object, are skipped with a warning.  Only a newline or a carriage return
        ends a line.  A file that cannot be read is left out, and a debug line
        names it.

        Args:
            experiment_path: Filesystem path to the experiment directory.
            test_name: Name of the test subdirectory.

        Returns:
            A list of event dicts sorted by the text of their ``timestamp``.
            The list is empty for a name ``get_test_detail`` gives ``None``
            for.
        """
        test_dir = self._test_dir(Path(experiment_path), test_name)
        events: list[dict[str, Any]] = []
        if test_dir is None:
            return events

        for filename in ["events.jsonl", "error_events.jsonl"]:
            events_file = test_dir / filename
            if self._paths.look_at(events_file):
                try:
                    text = FileUtils.read_text_bounded(events_file)
                    skipped = 0
                    # Not splitlines: a JSON text may hold a raw U+2028.
                    for line in text.split("\n"):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            event = json.loads(line)
                        except (ValueError, RecursionError):
                            # JSONDecodeError, or an integer too long to parse;
                            # RecursionError for a line nested too deeply
                            event = None
                        if not isinstance(event, dict):
                            skipped += 1
                            continue
                        # Normalize field names (some use event_type, some use type)
                        if "event_type" not in event and "type" in event:
                            event["event_type"] = event["type"]
                        if "event_id" not in event and "id" in event:
                            event["event_id"] = event["id"]
                        event["_source"] = filename
                        events.append(event)
                    if skipped:
                        logger.warning(
                            "Skipped %d malformed line(s) in %s", skipped, events_file
                        )
                except (OSError, FileOperationError) as e:
                    logger.debug("Failed to read %s: %s", events_file, e)
                    self._paths.could_not_read(events_file, e)

        events.sort(key=lambda e: shown_text(e.get("timestamp")))
        return events

    def get_experiment_events(self, experiment_path: str) -> list[dict[str, Any]]:
        """Parse the top-level experiment event log file.

        Reads ``experiment_events.log`` which may contain either
        JSON-Lines structured events or plain-text log lines.  Lines that
        cannot be parsed as a JSON object are wrapped in a dict with
        ``event_type: "log"`` and the line as ``data``'s ``message``.  Only a
        newline or a carriage return ends a line.

        Args:
            experiment_path: Filesystem path to the experiment directory.

        Returns:
            A list of event dicts sorted by the text of their ``timestamp``,
            empty if the file cannot be read.
        """
        exp_dir = Path(experiment_path)
        events: list[dict[str, Any]] = []

        # Try experiment_events.log (may contain structured or plain text)
        events_log = exp_dir / "experiment_events.log"
        if self._paths.look_at(events_log):
            try:
                text = FileUtils.read_text_bounded(events_log)
                # Not splitlines: a JSON text may hold a raw U+2028.
                for line in text.split("\n"):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        # JSONDecodeError, or an integer too long to parse;
                        # RecursionError for a line nested too deeply
                        event = None
                    if isinstance(event, dict):
                        if "event_type" not in event and "type" in event:
                            event["event_type"] = event["type"]
                        if "event_id" not in event and "id" in event:
                            event["event_id"] = event["id"]
                        events.append(event)
                    else:
                        # Plain text log line — wrap it
                        events.append(
                            {
                                "event_type": "log",
                                "timestamp": "",
                                "data": {"message": line},
                            }
                        )
            except (OSError, FileOperationError) as e:
                logger.debug("Failed to read experiment_events.log: %s", e)
                self._paths.could_not_read(events_log, e)

        events.sort(key=lambda e: shown_text(e.get("timestamp")))
        return events

    def get_service_logs(
        self, experiment_path: str, test_name: str, service_name: str
    ) -> dict[str, dict[str, Optional[str]]]:
        """Read stdout/stderr log content for each execution phase of a service.

        The directory layout is:
        ``<experiment>/<test>/logs/<service>/<phase>/stdout.log|stderr.log``

        If a ``compilation_status.txt`` file exists in a phase directory,
        its content is included under the ``"compilation_status"`` key.

        Args:
            experiment_path: Filesystem path to the experiment directory.
            test_name: Name of the test subdirectory.
            service_name: Name of the service (e.g. ``"picoquic_server"``).

        Returns:
            A dict keyed by phase name, where each value is a dict with
            keys ``"stdout"`` and ``"stderr"`` (each ``str`` or ``None``),
            and optionally ``"compilation_status"``.  A file that cannot be
            read counts as missing.  Phases with no
            non-empty content are omitted.  Returns an empty dict if the
            service directory does not exist, and for a name
            ``get_test_detail`` gives ``None`` for.
        """
        test_dir = self._test_dir(Path(experiment_path), test_name)
        if test_dir is None:
            return {}
        svc_dir = test_dir / "logs" / service_name
        if not self._paths.is_folder(svc_dir):
            return {}

        result: dict[str, dict[str, Optional[str]]] = {}
        try:
            phase_dirs = sorted(svc_dir.iterdir())
        except OSError as e:
            logger.warning("Error reading service dir %s: %s", svc_dir, e)
            self._paths.could_not_read(svc_dir, e)
            return {}
        for phase_dir in phase_dirs:
            if not self._paths.is_folder(phase_dir):
                continue
            phase_data: dict[str, Optional[str]] = {}
            for log_name in ["stdout.log", "stderr.log"]:
                log_file = phase_dir / log_name
                if self._paths.look_at(log_file):
                    try:
                        content = FileUtils.read_text_bounded(log_file)
                        phase_data[log_name.replace(".log", "")] = (
                            content if content.strip() else None
                        )
                    except (OSError, FileOperationError) as e:
                        phase_data[log_name.replace(".log", "")] = None
                        self._paths.could_not_read(log_file, e)
                else:
                    phase_data[log_name.replace(".log", "")] = None

            # Also include compilation_status.txt if present
            comp_status = phase_dir / "compilation_status.txt"
            if self._paths.look_at(comp_status):
                try:
                    phase_data["compilation_status"] = FileUtils.read_text_bounded(
                        comp_status
                    )
                except (OSError, FileOperationError) as e:
                    logger.warning("Error reading %s: %s", comp_status, e)
                    self._paths.could_not_read(comp_status, e)

            if any(v for v in phase_data.values()):
                result[phase_dir.name] = phase_data

        return result

    def get_analysis_results(
        self, experiment_path: str, test_name: str
    ) -> Optional[dict[str, Any]]:
        """Read post-run analysis JSON files from the test's ``analysis/`` directory.

        Each file is decoded with the host's encoding, or as UTF-8 if it starts
        with UTF-8's byte-order mark.  A file that cannot be read, cannot be
        decoded, cannot be parsed as JSON or is nested too deeply to parse is
        left out, and a debug line names it.

        Args:
            experiment_path: Filesystem path to the experiment directory.
            test_name: Name of the test subdirectory.

        Returns:
            A dict mapping filename stems to their parsed JSON content, or
            ``None`` if the ``analysis/`` directory does not exist or
            contains no parseable JSON files, and for a name
            ``get_test_detail`` gives ``None`` for.
        """
        test_dir = self._test_dir(Path(experiment_path), test_name)
        if test_dir is None:
            return None
        analysis_dir = test_dir / "analysis"
        if not self._paths.is_folder(analysis_dir):
            return None

        results: dict[str, Any] = {}
        try:
            entries = list(analysis_dir.iterdir())
        except OSError as e:
            logger.warning("Error reading analysis dir %s: %s", analysis_dir, e)
            self._paths.could_not_read(analysis_dir, e)
            return None
        for f in entries:
            if f.suffix == ".json" and self._paths.is_file(f):
                try:
                    with f.open("rb") as start:
                        is_marked = start.read(3) == codecs.BOM_UTF8
                    encoding = "utf-8-sig" if is_marked else None
                    data = json.loads(f.read_text(encoding=encoding))
                    results[f.stem] = data
                except (OSError, ValueError, RecursionError) as e:
                    # ValueError covers JSONDecodeError, UnicodeDecodeError and
                    # an integer too long to parse
                    logger.debug("Failed to parse analysis file %s: %s", f, e)
                    self._paths.could_not_read(f, e)
        return results if results else None

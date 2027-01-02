"""Metrics Data Loader for CLI commands.

Discovers and loads persisted metrics data from experiment output directories,
providing a clean interface for CLI commands to read real metrics.
"""

import json
import logging
import math
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# The experiment manager names each experiment's folder by its start time,
# YYYY-MM-DD_HH-MM-SS, followed by _<experiment name> when there is one. It
# keeps only ASCII letters, digits and '_' in the name, so a whole folder name
# must match: a copy such as '<start time>.bak' or '<start time>-copy' does not.
_EXPERIMENT_DIR_NAME = re.compile(
    r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\w+)?", re.ASCII
)
_START_TIME_LENGTH = len("YYYY-MM-DD_HH-MM-SS")

# What a figure that is present in metrics.json but is no finite, non-negative
# number reads as. The webapp and the ``panther metrics`` commands show it as it
# is or leave the figure out; ``show`` and the JSON export keep the file's value.
UNREADABLE = "n/a"

# The timings that hold the time of steps which are timed too: the whole run's,
# as the collector records it, and each whole test's, as the experiment manager
# and the test itself do.
_ENCLOSING_TIMING = re.compile(
    r"total_execution_time|test_case_.*_duration|timing\.test_case_total_.*",
    re.DOTALL,
)


def is_experiment_dir_name(name: str) -> bool:
    """Say whether a folder name is the name of an experiment's folder.

    The ``panther metrics`` commands and the webapp's results list both use
    this one rule.

    Args:
        name: A folder's base name.

    Returns:
        True for ``YYYY-MM-DD_HH-MM-SS``, optionally followed by ``_`` and
        ASCII letters, digits or underscores: the names ``ExperimentManager``
        builds. False for any other name, such as ``metrics`` or
        ``<start time>.bak``.
    """
    return _EXPERIMENT_DIR_NAME.fullmatch(name) is not None


def printable_path(path: Path) -> str:
    """Return a path as an error message prints it.

    Args:
        path: The path.

    Returns:
        The path as it is when every character of it is printable; otherwise
        its ``repr``, so that no control character reaches the terminal.
    """
    text = str(path)
    return text if text.isprintable() else repr(text)


def read_error_text(error: Exception) -> str:
    """Say why a file could not be read, without repeating the file's path.

    Args:
        error: What reading the file raised.

    Returns:
        The system's words for an OSError; otherwise the error's own text.
    """
    return str(getattr(error, "strerror", None) or error)


def unreadable_file_text(experiment_dir: Path, error: Exception) -> str:
    """Name an experiment's metrics.json and say why it could not be read.

    Args:
        experiment_dir: The folder that holds ``metrics/metrics.json``.
        error: What reading the file raised.

    Returns:
        str: One sentence without a full stop: the file's path and the reason.
    """
    shown = printable_path(experiment_dir / "metrics" / "metrics.json")
    return f"{shown} could not be read: {read_error_text(error)}"


def _metrics_file_state(folder: Path) -> Optional[bool]:
    """Say whether a folder holds a ``metrics/metrics.json`` file.

    The file is looked up with ``stat``, so that a folder the user cannot enter
    is told apart from a folder without the file.

    Args:
        folder: The folder to look in.

    Returns:
        True when ``metrics/metrics.json`` is a regular file; False when it is
        missing or is not a regular file (a folder, for one); None when the
        folder cannot be read, because looking it up raised another OSError,
        such as a permission error.
    """
    try:
        mode = (folder / "metrics" / "metrics.json").stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    return stat.S_ISREG(mode)


def is_finite_number(value: Any) -> bool:
    """Say whether a value read from the metrics is a finite number.

    Args:
        value: Any value of a ``metrics.json``.

    Returns:
        True for an int or a float that a finite float can hold; False for
        anything else: a bool, NaN, Infinity or an int of 400 digits included.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int above the largest float
        return False


def read_metric_number(
    section: Optional[Dict[str, Any]], key: str, missing: Optional[float] = None
) -> Any:
    """Read a count, a time, an average or a peak from a section of the metrics.

    The exporter writes numbers, but a hand-made or older ``metrics.json`` may
    hold a boolean, a string, null, a list, an infinite or a negative number in
    their place. Such a figure is unreadable, which is told apart from a missing
    one.

    Args:
        section: The mapping that may hold the figure, or None for a section
            that is there and is no mapping, as :func:`read_section` gives it.
        key: The figure's key.
        missing: What a missing key reads as at the caller.

    Returns:
        Any: The value when it is a finite number, as :func:`is_finite_number` tells,
        and not negative; ``missing`` when ``section`` has no such key; ``UNREADABLE``
        for any other value, null included, and for every figure of a section that is
        None.
    """
    if section is None:
        return UNREADABLE
    if key not in section:
        return missing
    value = section[key]
    return value if is_finite_number(value) and value >= 0 else UNREADABLE


def read_section(data: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """Return one named section of the metrics, such as ``summary``.

    Args:
        data: The metrics, or a section that holds others.
        key: The section's key.

    Returns:
        The section when it is a mapping; an empty dict when the key is missing;
        None when it holds anything else, such as null or a list.
    """
    section = data.get(key, {})
    return section if isinstance(section, dict) else None


class MetricsDataLoader:
    """Load metrics data from experiment output directories.

    Discovers experiment directories, locates metrics JSON files,
    and provides structured access to metrics data for CLI consumption.

    Attributes:
        output_dir: The folder that holds the experiment directories.
        load_error: Why the last ``load_metrics`` could not read its file; None
            when it could, or when there was no file.
    """

    def __init__(self, output_dir: Path = Path("outputs")):
        """Initialize with the base output directory."""
        self.output_dir = Path(output_dir)
        self.load_error: Optional[Exception] = None

    def find_latest_experiment(self) -> Optional[Path]:
        """Find the experiment directory that started last.

        Only considers directories that look like experiment outputs
        (timestamp-named dirs), so utility directories like 'metrics/' and
        other folders in the output directory are never named. The start time in
        the name decides; among directories of one start time, the most recently
        modified, and then the later name. A directory that vanishes meanwhile is
        skipped.

        Returns:
            Path to latest experiment directory, or None if none found.

        Raises:
            OSError: The output directory cannot be searched.
        """
        return next(iter(self._latest_first(self._experiment_dirs())), None)

    def find_experiments_with_metrics(self) -> List[Path]:
        """Find the experiment directories (named by start time) holding metrics.

        A directory that cannot be read is left out, as
        :meth:`find_unreadable_folders` names it. One that vanishes meanwhile is
        skipped.

        Returns:
            The experiment directories whose ``metrics/metrics.json`` is a
            file, the one that started last first; among directories of one
            start time, the most recently modified first, and then the later name.

        Raises:
            OSError: The output directory cannot be searched.
        """
        results = [d for d in self._experiment_dirs() if _metrics_file_state(d) is True]
        return self._latest_first(results)

    def find_skipped_folders_with_metrics(self) -> List[Path]:
        """Find the folders holding metrics that are not experiment directories.

        Auto-discovery reads only directories named by start time, so the
        ``metrics/metrics.json`` of any other folder, such as a renamed or
        copied experiment, is read only when that folder is named explicitly.
        A directory that cannot be read is left out, as
        :meth:`find_unreadable_folders` names it.

        Returns:
            The other directories of the output directory whose
            ``metrics/metrics.json`` is a file, sorted by name.

        Raises:
            OSError: The output directory cannot be searched.
        """
        return sorted(
            d
            for d in self._folders()
            if not is_experiment_dir_name(d.name) and _metrics_file_state(d) is True
        )

    def find_unreadable_folders(self) -> List[Path]:
        """Find the folders that cannot be searched for metrics.

        Looking for ``metrics/metrics.json`` in a folder the user cannot enter,
        such as one with mode 000, raises a permission error. Both finders
        leave such a folder out rather than fail, so its metrics, if it holds
        any, are neither read nor named; this method names it.

        Returns:
            The directories of the output directory, named by start time or
            not, where looking for ``metrics/metrics.json`` raised an OSError
            other than the path's absence, sorted by name.

        Raises:
            OSError: The output directory cannot be searched.
        """
        return sorted(d for d in self._folders() if _metrics_file_state(d) is None)

    @staticmethod
    def _latest_first(experiment_dirs: List[Path]) -> List[Path]:
        """Sort experiment directories by start time, the latest first.

        The start time is compared as the text at the front of the name, so one
        that is no real date has its place too. The modification time breaks a
        tie, and then the name. A directory that has vanished is left out.
        """
        found = []
        for folder in experiment_dirs:
            try:
                modified = folder.stat().st_mtime
            except FileNotFoundError:
                continue
            found.append((folder.name[:_START_TIME_LENGTH], modified, folder))
        return [folder for _, _, folder in sorted(found, reverse=True)]

    def _experiment_dirs(self) -> List[Path]:
        """List the directories in the output directory named by start time."""
        return [d for d in self._folders() if is_experiment_dir_name(d.name)]

    def _folders(self) -> List[Path]:
        """List the directories in the output directory; none when it is missing.

        Raises:
            OSError: The output directory cannot be searched, because the user
                may not list it, or not look at what it lists.
        """
        try:
            if not self.output_dir.exists():
                return []
            return [d for d in self.output_dir.iterdir() if d.is_dir()]
        except OSError as e:
            raise OSError(
                f"Output folder {printable_path(self.output_dir)} could not be "
                f"searched for metrics: {e}"
            ) from e

    @staticmethod
    def read_metrics_file(
        experiment_dir: Path,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Exception]]:
        """Read a folder's ``metrics/metrics.json``, or say why it cannot be read.

        Args:
            experiment_dir: The folder that may hold the file.

        Returns:
            ``(data, None)`` for a file that was read; ``(None, None)`` when
            there is no such file; ``(None, error)`` when the file is there and
            could not be opened (OSError) or parsed: it is not JSON or not
            UTF-8, holds a number of too many digits (all ValueError), or is
            nested too deeply (RecursionError); and when its top level is not an
            object, such as a list or null (TypeError).

        Raises:
            OSError: The file could not be looked up, as in a ``metrics/``
                folder the user may not enter.
        """
        metrics_file = experiment_dir / "metrics" / "metrics.json"
        if not metrics_file.exists():
            return None, None
        try:
            with open(metrics_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError, RecursionError) as e:
            return None, e
        if not isinstance(data, dict):
            return None, TypeError("its top level is not a JSON object")
        return data, None

    def load_metrics(
        self, experiment_dir: Optional[Path] = None
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Path]]:
        """Load metrics data from an experiment directory.

        If no experiment_dir is given, auto-discovers the experiment directory
        with metrics data that started last, by the start time in its name.

        Args:
            experiment_dir: Specific experiment directory to load from.

        Returns:
            Tuple of (metrics_data_dict, experiment_path); (None,
            experiment_path) when that directory has no metrics.json, or one
            that cannot be read, which is logged as a warning and kept in
            ``load_error``; (None, None) when no experiment directory with
            metrics was found.

        Raises:
            OSError: The output directory cannot be searched.
        """
        self.load_error = None
        if experiment_dir is None:
            experiments = self.find_experiments_with_metrics()
            if not experiments:
                return None, None
            experiment_dir = experiments[0]

        try:
            data, self.load_error = self.read_metrics_file(experiment_dir)
        except OSError as e:  # the file could not even be looked up
            data, self.load_error = None, e
        if self.load_error is not None:
            metrics_file = experiment_dir / "metrics" / "metrics.json"
            logger.warning(
                "Failed to load metrics from %s: %s", metrics_file, self.load_error
            )
        return data, experiment_dir

    # -- get_available_metrics and helpers --

    def get_available_metrics(self, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Extract available metric names/types/counts from loaded data.

        Args:
            data: Loaded metrics JSON data.

        Returns:
            List[Dict[str, Any]]: One dictionary per metric, with the keys name,
            category and count. The count of a phase, of the errors or of the resource
            samples that is unreadable is "n/a".
        """
        results: List[Dict[str, Any]] = []
        results.extend(self._extract_timing_metrics(data))
        results.extend(self._extract_resource_metrics(data))
        results.extend(self._extract_phase_metrics(data))
        results.extend(self._extract_error_metrics(data))
        results.extend(self._extract_raw_metrics(data))
        return results

    @staticmethod
    def _extract_timing_metrics(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        timing = read_section(data, "timing_metrics") or {}
        return [{"name": name, "category": "timing", "count": 1} for name in timing]

    @staticmethod
    def _extract_resource_metrics(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        results = []
        resource = data.get("resource_metrics", {})
        if isinstance(resource, dict):
            for section_name in ("cpu_usage", "memory_usage"):
                section = resource.get(section_name)
                if section and isinstance(section, dict):
                    results.append(
                        {
                            "name": section_name,
                            "category": "resource",
                            "count": read_metric_number(resource, "samples_count", 0),
                        }
                    )
        return results

    @staticmethod
    def _extract_phase_metrics(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        results = []
        phases = read_section(data, "phase_metrics") or {}
        for phase_name, phase_data in phases.items():
            if not isinstance(phase_data, dict):
                continue
            count = read_metric_number(phase_data, "count", 0)
            if count == UNREADABLE or count > 0:
                results.append(
                    {"name": phase_name, "category": "phase", "count": count}
                )
        return results

    @staticmethod
    def _extract_error_metrics(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        errors = read_section(data, "error_metrics")
        total_errors = read_metric_number(errors, "total_errors", 0)
        if total_errors == UNREADABLE or total_errors > 0:
            return [{"name": "errors", "category": "error", "count": total_errors}]
        return []

    @staticmethod
    def _extract_raw_metrics(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        results = []
        raw = data.get("raw_metrics", {})
        if isinstance(raw, dict):
            for section_key in ("counters", "gauges", "histograms"):
                section = raw.get(section_key, {})
                if isinstance(section, dict):
                    for name, value in section.items():
                        count = (
                            len(value)
                            if isinstance(value, list)
                            else (0 if value is None else 1)
                        )
                        results.append(
                            {"name": name, "category": section_key, "count": count}
                        )
        return results

    # -- get_metric_values and helpers --

    def get_metric_values(
        self, data: Dict[str, Any], name: str, limit: int = 10
    ) -> List[Dict[str, Any]]:
        """Get time-series values for a specific metric.

        The values are as the file holds them, an unreadable figure included. A
        section, or an entry of the raw resource and error lists, that is not a
        mapping is left out.

        Args:
            data: Loaded metrics JSON data.
            name: Metric name to look up.
            limit: Max number of values to return.

        Returns:
            List[Dict[str, Any]]: One dictionary per value, with the keys name, value
            and type, and for some metrics also timestamp.
        """
        results: List[Dict[str, Any]] = []
        results.extend(self._search_timing(data, name))
        results.extend(self._search_resource(data, name))
        results.extend(self._search_phases(data, name))
        results.extend(self._search_errors(data, name))
        results.extend(self._search_raw_sections(data, name, limit))
        results.extend(self._search_raw_resource_list(data, name, limit))
        results.extend(self._search_raw_errors_list(data, name, limit))
        return results[:limit]

    @staticmethod
    def _search_timing(data: Dict[str, Any], name: str) -> List[Dict[str, Any]]:
        timing = read_section(data, "timing_metrics") or {}
        if name in timing:
            return [{"name": name, "value": timing[name], "type": "timing"}]
        return []

    @staticmethod
    def _search_resource(data: Dict[str, Any], name: str) -> List[Dict[str, Any]]:
        results = []
        resource = data.get("resource_metrics", {})
        if isinstance(resource, dict) and name in resource:
            section = resource[name]
            if isinstance(section, dict):
                for stat_name, stat_value in section.items():
                    results.append(
                        {
                            "name": f"{name}.{stat_name}",
                            "value": stat_value,
                            "type": "resource",
                        }
                    )
        return results

    @staticmethod
    def _search_phases(data: Dict[str, Any], name: str) -> List[Dict[str, Any]]:
        results = []
        phase = data.get("phase_metrics", {})
        if isinstance(phase, dict):
            for phase_name, phase_data in phase.items():
                if isinstance(phase_data, dict) and phase_name.lower() == name.lower():
                    results.append(
                        {
                            "name": phase_name,
                            "timestamp": None,
                            "value": phase_data,
                            "type": "phase",
                        }
                    )
        return results

    @staticmethod
    def _search_errors(data: Dict[str, Any], name: str) -> List[Dict[str, Any]]:
        errors = data.get("error_metrics", {})
        if isinstance(errors, dict) and name.lower() in ("errors", "error"):
            error_summary = {
                k: v
                for k, v in errors.items()
                if k != "error_categories" and not isinstance(v, (dict, list))
            }
            if error_summary:
                return [
                    {
                        "name": "error_summary",
                        "timestamp": None,
                        "value": error_summary,
                        "type": "error",
                    }
                ]
        return []

    @staticmethod
    def _search_raw_sections(
        data: Dict[str, Any], name: str, limit: int
    ) -> List[Dict[str, Any]]:
        results = []
        raw = data.get("raw_metrics", {})
        if not isinstance(raw, dict):
            return results
        for section_key in ("counters", "gauges", "histograms"):
            section = raw.get(section_key, {})
            if isinstance(section, dict) and name in section:
                val = section[name]
                if isinstance(val, list):
                    for item in val[:limit]:
                        results.append(
                            {"name": name, "value": item, "type": section_key}
                        )
                else:
                    results.append({"name": name, "value": val, "type": section_key})
        return results

    @staticmethod
    def _search_raw_resource_list(
        data: Dict[str, Any], name: str, limit: int
    ) -> List[Dict[str, Any]]:
        results = []
        raw = data.get("raw_metrics", {})
        if not isinstance(raw, dict):
            return results
        resource_list = raw.get("resource_metrics", [])
        if isinstance(resource_list, list):
            matching = [
                r
                for r in resource_list
                if isinstance(r, dict) and r.get("name") == name
            ]
            for item in matching[:limit]:
                results.append(
                    {
                        "name": name,
                        "value": item.get("value"),
                        "timestamp": item.get("timestamp"),
                        "type": "resource",
                    }
                )
        return results

    @staticmethod
    def _search_raw_errors_list(
        data: Dict[str, Any], name: str, limit: int
    ) -> List[Dict[str, Any]]:
        results = []
        raw = data.get("raw_metrics", {})
        if not isinstance(raw, dict):
            return results
        errors_list = raw.get("errors", [])
        if isinstance(errors_list, list) and name in ("errors", "error_occurred"):
            entries = [e for e in errors_list if isinstance(e, dict)]
            for item in entries[:limit]:
                metadata = read_section(item, "metadata") or {}
                results.append(
                    {
                        "name": "error",
                        "value": metadata.get("error_message", "unknown"),
                        "timestamp": item.get("timestamp"),
                        "type": "error",
                    }
                )
        return results

    # -- get_summary and helpers --

    def get_summary(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Get summary statistics from loaded metrics data.

        A count or a time that is no finite number, is a boolean or is negative
        reads "n/a"; an average or a peak like that leaves out its own line
        only. In a ``summary`` or an ``error_metrics`` that is not a mapping,
        every figure is unreadable. Any other section like that is left out, as
        are error categories that are not a mapping.

        A missing count reads 0, and so do the sample count and the error total
        of a missing section, while a missing or empty ``summary`` has no line at
        all. A missing time has no line, a missing average leaves out its peak's
        line too, and a missing peak reads 0.0% beside a readable average.

        The timing total adds up the timing values, and the count beside it
        counts them, but for the time of the whole run and of each whole test,
        which hold the time of steps that are timed too. One unreadable value
        among those added up makes the total "n/a", as does a sum that is not
        finite.

        Args:
            data: Loaded metrics JSON data.

        Returns:
            Summary dict with export_metadata, timing stats, resource stats, errors.
        """
        summary: Dict[str, Any] = {}
        summary.update(self._summarize_export_metadata(data))
        summary.update(self._summarize_overview(data))
        summary.update(self._summarize_timing(data))
        summary.update(self._summarize_resources(data))
        summary.update(self._summarize_errors(data))
        return summary

    @staticmethod
    def _summarize_export_metadata(data: Dict[str, Any]) -> Dict[str, Any]:
        export_meta = read_section(data, "export_metadata")
        if export_meta:
            return {
                "export_timestamp": export_meta.get("timestamp", "unknown"),
                "export_format": export_meta.get("export_format", "unknown"),
            }
        return {}

    @staticmethod
    def _summarize_overview(data: Dict[str, Any]) -> Dict[str, Any]:
        summary: Dict[str, Any] = {}
        data_summary = read_section(data, "summary")
        if data_summary != {}:
            for key in (
                "total_experiments",
                "successful_experiments",
                "failed_experiments",
                "total_test_cases",
                "error_count",
            ):
                summary[key] = read_metric_number(data_summary, key, 0)
            total_time = read_metric_number(data_summary, "total_execution_time")
            if total_time == UNREADABLE:
                summary["total_execution_time"] = UNREADABLE
            elif total_time is not None:
                summary["total_execution_time"] = f"{total_time:.2f}s"
        return summary

    @staticmethod
    def _summarize_timing(data: Dict[str, Any]) -> Dict[str, Any]:
        timing = read_section(data, "timing_metrics") or {}
        values = [
            read_metric_number(timing, name)
            for name in timing
            if not _ENCLOSING_TIMING.fullmatch(name)
        ]
        if not values:
            return {}
        # One unreadable value leaves the sum of the others no total.
        total = None if UNREADABLE in values else sum(values)
        return {
            "timing_metric_count": len(values),
            "total_timing": f"{total:.2f}s" if is_finite_number(total) else UNREADABLE,
        }

    @staticmethod
    def _summarize_resources(data: Dict[str, Any]) -> Dict[str, Any]:
        summary: Dict[str, Any] = {}
        resource = data.get("resource_metrics", {})
        if isinstance(resource, dict):
            for section, average_line, peak_line in (
                ("cpu_usage", "avg_cpu", "peak_cpu"),
                ("memory_usage", "avg_memory", "peak_memory"),
            ):
                usage = resource.get(section, {})
                if not isinstance(usage, dict) or "average" not in usage:
                    continue
                average = read_metric_number(usage, "average")
                peak = read_metric_number(usage, "peak")
                if average != UNREADABLE:
                    summary[average_line] = f"{average:.1f}%"
                    if peak is None:
                        peak = 0  # beside an average, a missing peak reads 0.0%
                if peak is not None and peak != UNREADABLE:
                    summary[peak_line] = f"{peak:.1f}%"
            summary["resource_samples"] = read_metric_number(
                resource, "samples_count", 0
            )
        return summary

    @staticmethod
    def _summarize_errors(data: Dict[str, Any]) -> Dict[str, Any]:
        errors = read_section(data, "error_metrics")
        summary: Dict[str, Any] = {
            "total_errors": read_metric_number(errors, "total_errors", 0)
        }
        categories = read_section(errors or {}, "error_categories")
        if categories:
            summary["error_categories"] = {
                name: read_metric_number(categories, name) for name in categories
            }
        return summary

    # -- dashboard / webapp helpers --

    @staticmethod
    def get_stat_cards(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Get stat-card data derived from persisted metrics.

        Returns a list of dicts with keys ``title``, ``value``, and ``color``
        suitable for the webapp ``stat_card`` component, which gives ``color``
        to the card's icon, not to its value. The success rate is the share of
        successes among the experiments that recorded an outcome (successful
        or failed); its icon is green when none of them failed and red
        otherwise, as the error count's is green only with no error. The
        success rate reads "n/a" beside a grey icon when no experiment
        recorded an outcome. A count that is no finite number, is a boolean or
        is negative reads "n/a" beside a grey icon, and so does the success rate
        when either of its two counts is such a value, whatever the other one
        holds. An execution time like that, or a missing one, reads "n/a" too,
        and its icon stays purple. A missing count reads 0. In a summary that is
        there and is not a mapping, every figure is unreadable.
        """
        summary = read_section(data, "summary")
        total_exp = read_metric_number(summary, "total_experiments", 0)
        success_exp = read_metric_number(summary, "successful_experiments", 0)
        failed_exp = read_metric_number(summary, "failed_experiments", 0)
        error_count = read_metric_number(summary, "error_count", 0)
        total_time = read_metric_number(summary, "total_execution_time")

        if UNREADABLE in (success_exp, failed_exp) or success_exp + failed_exp == 0:
            # An outcome count cannot be read, or no experiment recorded an
            # outcome, so there is no rate to show.
            success_rate_card = {
                "title": "Success Rate",
                "value": "n/a",
                "color": "grey",
            }
        else:
            success_rate = success_exp / (success_exp + failed_exp) * 100
            success_rate_card = {
                "title": "Success Rate",
                "value": f"{success_rate:.1f}%",
                "color": "green" if failed_exp == 0 else "red",
            }

        if error_count == UNREADABLE:
            error_color = "grey"
        else:
            error_color = "red" if error_count > 0 else "green"

        return [
            {
                "title": "Total Experiments",
                "value": total_exp,
                "color": "grey" if total_exp == UNREADABLE else "blue",
            },
            success_rate_card,
            {
                "title": "Total Execution Time",
                "value": (
                    "n/a" if total_time in (None, UNREADABLE) else f"{total_time:.2f}s"
                ),
                "color": "purple",
            },
            {
                "title": "Error Count",
                "value": error_count,
                "color": error_color,
            },
        ]

    @staticmethod
    def get_timeseries(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Get time-series resource data grouped by timestamp for charts.

        Extracts resource metric snapshots from ``raw_metrics.resource_metrics``
        and groups them by rounded timestamp so each entry contains all metric
        values recorded at that instant (e.g. ``cpu_percent``, ``memory_percent``).
        A snapshot whose timestamp is no finite number, or is a boolean, is left
        out. The values are as the file holds them; of several in one second the
        last readable one counts.

        Returns a sorted list of dicts keyed by metric name.
        """
        raw = data.get("raw_metrics", {})
        if not isinstance(raw, dict):
            return []

        resource_list = raw.get("resource_metrics", [])
        if not isinstance(resource_list, list):
            return []

        by_timestamp: Dict[int, Dict[str, Any]] = {}
        for entry in resource_list:
            if not isinstance(entry, dict):
                continue
            ts = entry.get("timestamp")
            if not is_finite_number(ts):
                continue
            rounded_ts = round(ts)
            if rounded_ts not in by_timestamp:
                by_timestamp[rounded_ts] = {"timestamp": rounded_ts}

            name = entry.get("name", "")
            if name and "value" in entry:
                values = by_timestamp[rounded_ts]
                if (
                    name not in values
                    or read_metric_number(entry, "value") != UNREADABLE
                ):
                    values[name] = entry["value"]

        return sorted(by_timestamp.values(), key=lambda x: x["timestamp"])

    @staticmethod
    def get_performance_insights(data: Dict[str, Any]) -> Dict[str, Any]:
        """Analyze persisted metrics for bottlenecks, alerts, and recommendations.

        Returns a dict with keys:
        - ``performance_score``: "excellent" | "good" | "fair" | "poor", or
          "unknown" when a figure it reads is unreadable
        - ``bottlenecks``: list of slow operations (>10 s average)
        - ``alerts``: list of warning/critical strings
        - ``recommendations``: list of actionable suggestions

        The score reads the summary's error count, the error section's total,
        the successful and failed counts, and the CPU and memory averages and
        peaks. An error count or an error total above 0 makes it "poor". One of
        these figures that is no finite number, is a boolean or is negative is
        unreadable, and so is every figure of a ``summary`` or an
        ``error_metrics`` that is not a mapping: the score is then "unknown",
        whatever the others hold. An unreadable average or peak raises no alert
        and does not stop the other figure's, and an unreadable count gives no
        failure rate. A missing key reads as 0.

        The bottlenecks leave out an unreadable timing, and the time of the
        whole run and of each whole test, which hold the time of steps that are
        timed too.
        """
        insights: Dict[str, Any] = {
            "performance_score": "unknown",
            "bottlenecks": [],
            "recommendations": [],
            "alerts": [],
        }

        # -- timing bottlenecks --
        timing = read_section(data, "timing_metrics") or {}
        for op_name in timing:
            if _ENCLOSING_TIMING.fullmatch(op_name):
                continue
            value = read_metric_number(timing, op_name)
            if value != UNREADABLE and value > 10:
                insights["bottlenecks"].append(
                    {
                        "operation": op_name.replace("_duration", ""),
                        "average_time": value,
                        "total_time": value,
                        "call_count": 1,
                    }
                )

        # Every figure the score reads, to tell whether one is unreadable.
        score_figures: List[Any] = []

        # -- resource alerts --
        resource = data.get("resource_metrics", {})
        if isinstance(resource, dict):
            cpu = resource.get("cpu_usage", {})
            mem = resource.get("memory_usage", {})

            if isinstance(cpu, dict):
                peak_cpu = read_metric_number(cpu, "peak", 0)
                avg_cpu = read_metric_number(cpu, "average", 0)
                score_figures += [peak_cpu, avg_cpu]
                if peak_cpu != UNREADABLE and peak_cpu > 95:
                    insights["alerts"].append("Critical: CPU usage reached 95%+")
                    insights["recommendations"].append(
                        "Consider reducing CPU-intensive operations"
                    )
                elif avg_cpu != UNREADABLE and avg_cpu > 80:
                    insights["alerts"].append("Warning: High average CPU usage")

            if isinstance(mem, dict):
                peak_mem = read_metric_number(mem, "peak", 0)
                avg_mem = read_metric_number(mem, "average", 0)
                score_figures += [peak_mem, avg_mem]
                if peak_mem != UNREADABLE and peak_mem > 95:
                    insights["alerts"].append("Critical: Memory usage reached 95%+")
                    insights["recommendations"].append(
                        "Consider optimizing memory usage"
                    )
                elif avg_mem != UNREADABLE and avg_mem > 80:
                    insights["alerts"].append("Warning: High average memory usage")

        # -- error rate alert --
        # Over the experiments that recorded an outcome, as the Success Rate
        # stat card counts them.
        summary = read_section(data, "summary")
        failed_exp = read_metric_number(summary, "failed_experiments", 0)
        successes = read_metric_number(summary, "successful_experiments", 0)
        score_figures += [failed_exp, successes]
        if UNREADABLE not in (failed_exp, successes):
            outcomes = successes + failed_exp
            if outcomes > 0 and (failed_exp / outcomes) > 0.2:
                insights["alerts"].append(
                    f"Warning: High failure rate ({failed_exp / outcomes:.0%})"
                )

        # -- performance score --
        error_count = read_metric_number(summary, "error_count", 0)
        errors = read_section(data, "error_metrics")
        total_errors = read_metric_number(errors, "total_errors", 0)
        score_figures += [error_count, total_errors]
        if UNREADABLE in score_figures:
            insights["performance_score"] = "unknown"
        elif error_count == 0 and total_errors == 0:
            if len(insights["alerts"]) == 0:
                insights["performance_score"] = "excellent"
            elif len(insights["alerts"]) < 3:
                insights["performance_score"] = "good"
            else:
                insights["performance_score"] = "fair"
        else:
            insights["performance_score"] = "poor"

        return insights

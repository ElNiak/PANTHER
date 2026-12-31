"""Results Manager Module - Test result collection, aggregation, and export.

Provides three cooperating classes for comprehensive test result management:

- **ResultAggregator**: Thread-safe collection and aggregation of test results
  from multiple test runs, with per-test grouping and per-category counts.
- **ResultsExporter**: Multi-format export (JSON, CSV, HTML, Markdown) of
  aggregated results for reporting and CI/CD integration.
- **ResultsManager**: An ``IObserver`` that combines aggregation and export,
  automatically collecting ``TestResultEvent`` and ``EnhancedResultEvent``
  instances from the event stream.

Export formats:
    - ``json`` -- Full results with summary, pretty-printed
    - ``csv`` -- Flattened row-per-result, all data fields as columns
    - ``html`` -- Styled HTML table with pass/fail coloring
    - ``md`` -- Markdown table suitable for CI reports

Example:
    Using ResultsManager as an observer::

        from panther.core.observer.management.results_manager import ResultsManager

        mgr = ResultsManager(output_dir="./reports")
        event_manager.register_observer(mgr, priority=10)
        # ... run tests, events flow through ...
        mgr.export_results("json")  # writes ./reports/test_results_<ts>.json
        summary = mgr.get_summary()

See Also:
    `panther.core.observer.management.event_manager.EventManager`
"""

import csv
import json
import logging
import os
import re
import reprlib
import threading
from collections.abc import Mapping
from datetime import datetime
from html import escape
from typing import Any, Callable, Dict, List, Optional, TypeVar, Union

from panther.core.events.base.event_base import BaseEvent as Event
from panther.core.events.test.events import EnhancedResultEvent, TestResultEvent
from panther.core.observer.base.observer_interface import IObserver
from panther.core.utils.format_utils import markdown_cell

# Type variable for generic result data
T = TypeVar("T")

# The fraction of a second in an ISO timestamp, before any UTC offset
_SECOND_FRACTION = re.compile(r"(?<=\d\d:\d\d:\d\d)\.(\d+)(?=([+-]\d\d:\d\d)?$)")


def _six_digit_fraction(match: "re.Match[str]") -> str:
    """Return a fraction of a second of 3 or 6 digits as it is, others as 6.

    Args:
        match: A match of ``_SECOND_FRACTION``.

    Returns:
        str: The fraction with its dot, padded with zeros or cut to 6 digits
        unless it has 3 or 6.
    """
    digits = match.group(1)
    if len(digits) in (3, 6):
        return match.group(0)
    return "." + (digits + "000000")[:6]


class ResultAggregator:
    """Aggregates test results from multiple test runs with thread safety.

    Collects, tracks, and aggregates test results across multiple test runs
    or sessions. Groups results by test name and counts them by category, with
    automatic success/failure counting and timing.

    Attributes:
        results: All collected result dictionaries.
        result_by_test: Results grouped by test name.
        success_count: Number of successful results.
        failure_count: Number of failed results.
        start_time: Earliest result timestamp seen.
        end_time: Latest result timestamp seen.
        category_stats: Per-category success/failure counts.
    """

    def __init__(self):
        """Initialize a new ResultAggregator."""
        self.results: List[Dict[str, Any]] = []
        self.result_by_test: Dict[str, List[Dict[str, Any]]] = {}
        self.success_count = 0
        self.failure_count = 0
        self.start_time: Optional[datetime] = None
        self.end_time: Optional[datetime] = None
        self.category_stats: Dict[str, Dict[str, int]] = {}  # Statistics by category
        self.lock = threading.RLock()
        self.logger = logging.getLogger("ResultAggregator")

    def _ensure_iso_format(self, timestamp_str: Any) -> str:
        """Ensures a timestamp string is in ISO format.

        A trailing "Z" or "z" is written as "+00:00", and a fraction of a
        second of other than 3 or 6 digits is padded with zeros or cut (not
        rounded) to 6, as Python 3.10's ``fromisoformat`` reads only those. A
        datetime gives its own time. A value that no format reads, a number
        among them, gives the current time; on Python 3.10 so does an offset
        written without a colon ("+0200").

        Args:
            timestamp_str: The timestamp to check/convert: a string, a
                datetime, or any other value (which gives the current time)

        Returns:
            str: ISO formatted timestamp string
        """
        try:
            if not timestamp_str:
                return datetime.now().isoformat()

            if isinstance(timestamp_str, datetime):
                return timestamp_str.isoformat()

            if isinstance(timestamp_str, str):
                if timestamp_str[-1] in ("Z", "z"):
                    timestamp_str = timestamp_str[:-1] + "+00:00"
                timestamp_str = _SECOND_FRACTION.sub(_six_digit_fraction, timestamp_str)

            # Try parsing as ISO format
            datetime.fromisoformat(timestamp_str)
            return timestamp_str
        except (ValueError, TypeError):
            # If not ISO format, try to parse with different formats
            for fmt in ["%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%d-%m-%Y %H:%M:%S"]:
                try:
                    dt = datetime.strptime(timestamp_str, fmt)
                    return dt.isoformat()
                except (ValueError, TypeError):
                    continue

            # If all parsing fails, return current time
            return datetime.now().isoformat()

    @staticmethod
    def _copied_tags(tags: Any) -> Any:
        """Return a copy of a tags list, so the record does not share the source's.

        Args:
            tags: The tags value the result carries

        Returns:
            Any: A new list for a list; any other value as it is
        """
        return list(tags) if isinstance(tags, list) else tags

    def _extract_result_data(
        self, result: Union[TestResultEvent, EnhancedResultEvent, Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Extract standardized result data from various result sources.

        Args:
            result: The result source (event or dictionary)

        Returns:
            Dict[str, Any]: Standardized result data
        """
        if isinstance(result, EnhancedResultEvent):
            # Handle EnhancedResultEvent
            result_data = {
                "test_name": result.test_name,
                "result": result.result,
                "timestamp": result.data.get("timestamp", datetime.now().isoformat()),
                "data": result.data,
                "metadata": result.metadata,
                "category": result.category,
                "tags": self._copied_tags(result.tags),
                "result_data": result.get_result_data(),
            }
        elif isinstance(result, TestResultEvent):
            # Handle TestResultEvent
            result_data = {
                "test_name": result.test_name,
                "result": result.result,
                "timestamp": result.data.get("timestamp", datetime.now().isoformat()),
                "data": result.data,
                "metadata": result.metadata,
                "category": result.metadata.get("category", "default"),
                "tags": self._copied_tags(result.metadata.get("tags", [])),
            }
        else:
            # Handle dictionary
            result_data = result.copy() if result else {}

            # Ensure standard fields exist
            if "test_name" not in result_data:
                result_data["test_name"] = "unknown_test"
            if "timestamp" not in result_data:
                result_data["timestamp"] = datetime.now().isoformat()
            if "category" not in result_data:
                result_data["category"] = "default"
            if "tags" not in result_data:
                result_data["tags"] = []
            result_data["tags"] = self._copied_tags(result_data["tags"])
            if "metadata" not in result_data:
                result_data["metadata"] = {}
            if "data" not in result_data and "result_data" in result_data:
                result_data["data"] = {"result_data": result_data["result_data"]}
            elif "data" not in result_data:
                result_data["data"] = {}

        # Ensure timestamp is in ISO format
        result_data["timestamp"] = self._ensure_iso_format(result_data["timestamp"])

        return result_data

    def _grouping_key(self, field: str, value: Any) -> Any:
        """Return the value a result is grouped under for one of its fields.

        The storage statistics are written as JSON keyed by test name and by
        category, and a JSON key is a string, a number, a boolean or null.

        Args:
            field: The field's name as the warning gives it
            value: The field's value in the result

        Returns:
            Any: The value as it is when JSON can write it as a key and it can
            be hashed; otherwise its text, named in a WARNING
        """
        if value is None or isinstance(value, (str, int, float, bool)):
            try:
                hash(value)
                return value
            except TypeError:
                # An instance of a subclass that defines equality alone
                reason = "cannot be hashed"
        else:
            reason = "is not text, a number, true/false or null"
        # An exact str: a subclass's __str__ may return the same unhashable value
        text = str.__str__(str(value))
        self.logger.warning(
            "The %s %r of a result %s; the result is recorded under its text",
            field,
            value,
            reason,
        )
        return text

    def add_result(
        self, result: Union[TestResultEvent, EnhancedResultEvent, Dict[str, Any]]
    ):
        """Add a test result to the aggregator.

        A test name or a category that JSON cannot write as a key (a list or a
        tuple, say), or that cannot be hashed, is recorded as its text, with a
        WARNING naming it.

        Args:
            result: Test result event or result data dictionary
        """
        with self.lock:
            # Extract standardized data
            result_data = self._extract_result_data(result)

            # Read the grouping keys before any count changes, so a result is
            # recorded whole
            test_name = self._grouping_key(
                "test name", result_data.get("test_name", "unknown")
            )
            category = self._grouping_key(
                "category", result_data.get("category", "default")
            )
            result_data["test_name"] = test_name
            result_data["category"] = category

            # Update success/failure counts
            if result_data.get("result", False):
                self.success_count += 1
            else:
                self.failure_count += 1

            # Add to results list
            self.results.append(result_data)

            # Group by test name
            if test_name not in self.result_by_test:
                self.result_by_test[test_name] = []
            self.result_by_test[test_name].append(result_data)

            # Count by category
            if category not in self.category_stats:
                self.category_stats[category] = {"success": 0, "failure": 0}

            # Update category stats
            if result_data.get("result", False):
                self.category_stats[category]["success"] += 1
            else:
                self.category_stats[category]["failure"] += 1

            # Update timing. A timestamp with a UTC offset is read as naive
            # local time, as the run's own timestamps are, so the two kinds
            # compare and subtract
            try:
                timestamp = datetime.fromisoformat(result_data["timestamp"])
                if timestamp.tzinfo is not None:
                    timestamp = timestamp.astimezone().replace(tzinfo=None)
                if self.start_time is None or timestamp < self.start_time:
                    self.start_time = timestamp
                if self.end_time is None or timestamp > self.end_time:
                    self.end_time = timestamp
            except (ValueError, TypeError, OverflowError):
                # A timestamp whose offset puts it beyond the datetime limits
                # once converted to local time is timed at the current time,
                # like any other timestamp. The conversion goes through UTC, so
                # a local time in range can still overflow. ValueError and
                # TypeError are caught too, though _ensure_iso_format leaves
                # only a string fromisoformat reads
                now = datetime.now()
                if self.start_time is None or now < self.start_time:
                    self.start_time = now
                if self.end_time is None or now > self.end_time:
                    self.end_time = now

    def get_summary(self) -> Dict[str, Any]:
        """Get a summary of all test results.

        Returns:
            Dict[str, Any]: Result summary, read under the aggregator's lock
        """
        with self.lock:
            total = self.success_count + self.failure_count

            return {
                "total_tests": total,
                "successful": self.success_count,
                "failed": self.failure_count,
                "success_rate": self.success_count / total if total > 0 else 0,
                "start_time": self.start_time.isoformat() if self.start_time else None,
                "end_time": self.end_time.isoformat() if self.end_time else None,
                "duration": (
                    (self.end_time - self.start_time).total_seconds()
                    if self.start_time and self.end_time
                    else None
                ),
                "tests": list(self.result_by_test.keys()),
            }

    def get_results_by_test(self, test_name: str) -> List[Dict[str, Any]]:
        """Get all results for a specific test.

        Args:
            test_name: Name of the test

        Returns:
            List[Dict[str, Any]]: A new list of the test's results, taken under
            the aggregator's lock
        """
        with self.lock:
            return list(self.result_by_test.get(test_name, []))

    def get_all_results(self) -> List[Dict[str, Any]]:
        """Get all collected test results.

        Returns:
            List[Dict[str, Any]]: A new list of every result, taken under the
            aggregator's lock
        """
        with self.lock:
            return list(self.results)

    def get_category_stats(self) -> Dict[str, Dict[str, int]]:
        """Get the per-category success/failure counts.

        Returns:
            Dict[str, Dict[str, int]]: A copy of the counts (each category's
            counts copied too), taken under the aggregator's lock
        """
        with self.lock:
            return {
                category: dict(counts)
                for category, counts in self.category_stats.items()
            }

    def snapshot(self) -> Dict[str, Any]:
        """Get the summary and the results at one moment.

        Both are read under one hold of the aggregator's lock, so a result
        added meanwhile is in both or in neither.

        Returns:
            Dict[str, Any]: ``summary`` as ``get_summary`` gives it and
            ``results`` as ``get_all_results`` gives it
        """
        with self.lock:
            return {
                "summary": self.get_summary(),
                "results": self.get_all_results(),
            }

    def clear(self):
        """Clear all collected results and their per-category counts."""
        with self.lock:
            self.results = []
            self.result_by_test = {}
            self.success_count = 0
            self.failure_count = 0
            self.start_time = None
            self.end_time = None
            self.category_stats = {}


class ResultsExporter:
    """Exports test results in JSON, CSV, HTML, and Markdown formats.

    Wraps a ``ResultAggregator`` and provides format-specific export methods
    for generating report files from collected test results.

    Attributes:
        SUPPORTED_FORMATS: List of format strings (``json``, ``csv``, ``html``, ``md``).
        aggregator: The ``ResultAggregator`` providing result data.
    """

    SUPPORTED_FORMATS = ["json", "csv", "html", "md"]

    def __init__(self, results_aggregator: ResultAggregator):
        """Initialize a new ResultsExporter.

        Args:
            results_aggregator: The aggregator with results to export
        """
        self.aggregator = results_aggregator
        self.logger = logging.getLogger("ResultsExporter")

    def export_to_json(self, output_path: str, pretty: bool = True) -> bool:
        """Export results to JSON format.

        Args:
            output_path: Path to write the JSON file
            pretty: Whether to format the JSON for readability

        Returns:
            bool: True if export successful, False otherwise
        """
        try:
            snapshot = self.aggregator.snapshot()
            data = {
                "summary": snapshot["summary"],
                "results": snapshot["results"],
            }

            # A value json cannot write by itself (a datetime, a Path) is
            # written as its text, so a result never stops the file part-way
            with open(output_path, "w", encoding="utf-8") as f:
                if pretty:
                    json.dump(data, f, indent=2, default=str)
                else:
                    json.dump(data, f, default=str)

            self.logger.info("Exported test results to JSON: %s", output_path)
            return True
        except (OSError, ValueError, TypeError) as e:
            self.logger.error("Error exporting results to JSON: %s", e)
            return False

    def export_to_csv(self, output_path: str) -> bool:
        """Export results to CSV format.

        The ``test_name``, ``result`` and ``timestamp`` columns hold the
        result's own values, as the JSON export's top-level fields do. Each key
        of a result's data gets a column of the same name, except those three:
        their column is ``data.<key>`` (with ``data.`` repeated while a data key
        has that name).

        A result whose data is not a mapping keeps its row and adds no column;
        one WARNING names all the data left out so, each value in short, None
        excepted.

        Args:
            output_path: Path to write the CSV file

        Returns:
            bool: True if export successful, False otherwise
        """
        try:
            results = self.aggregator.get_all_results()
            if not results:
                self.logger.warning("No results to export to CSV")
                return False

            # Collect all possible fields
            own_columns = ("test_name", "result", "timestamp")
            data_keys = set()
            data_by_result = []
            left_out = []
            for result in results:
                data = result.get("data")
                if not isinstance(data, Mapping):
                    if data is not None:
                        try:
                            shown = reprlib.repr(data)
                        except Exception:
                            # reprlib raises for an integer with more digits than
                            # Python writes out, and for an object whose class is
                            # named like a built-in container. Neither may end the
                            # export of the other results
                            self.logger.debug(
                                "Cannot build the text of left-out data", exc_info=True
                            )
                            shown = (
                                f"<{type(data).__name__} whose text cannot be built>"
                            )
                        left_out.append(f"{result.get('test_name', '')}: {shown}")
                    data = {}
                data_keys.update(data.keys())
                data_by_result.append(data)
            if left_out:
                self.logger.warning(
                    "The CSV export leaves out result data that is not a mapping: %s",
                    ", ".join(left_out),
                )

            # A data key named like one of the result's own columns gets a
            # column that no other data key has
            renamed = {}
            for key in own_columns:
                if key in data_keys:
                    renamed[key] = f"data.{key}"
                    while renamed[key] in data_keys:
                        renamed[key] = f"data.{renamed[key]}"
            fieldnames = {*own_columns, *data_keys, *renamed.values()}

            with open(output_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=sorted(fieldnames))
                writer.writeheader()

                for result, data in zip(results, data_by_result):
                    # Flatten the result structure for CSV
                    row = {
                        "test_name": result.get("test_name", ""),
                        "result": str(result.get("result", "")),
                        "timestamp": result.get("timestamp", ""),
                    }

                    # Add data fields
                    for key, value in data.items():
                        row[renamed.get(key, key)] = (
                            str(value) if value is not None else ""
                        )

                    writer.writerow(row)

            self.logger.info("Exported test results to CSV: %s", output_path)
            return True
        except (OSError, ValueError, TypeError) as e:
            self.logger.error("Error exporting results to CSV: %s", e)
            return False

    def export_to_html(self, output_path: str) -> bool:
        """Export results to HTML format.

        # TODO: use jinja.

        Args:
            output_path: Path to write the HTML file

        Returns:
            bool: True if export successful, False otherwise
        """
        try:
            snapshot = self.aggregator.snapshot()
            summary = snapshot["summary"]
            results = snapshot["results"]

            html = [
                "<!DOCTYPE html>",
                "<html>",
                "<head>",
                "  <title>Test Results</title>",
                "  <style>",
                "    body { font-family: Arial, sans-serif; margin: 20px; }",
                "    table { border-collapse: collapse; width: 100%; }",
                "    th, td { text-align: left; padding: 8px; }",
                "    tr:nth-child(even) { background-color: #f2f2f2; }",
                "    th { background-color: #4CAF50; color: white; }",
                "    .success { color: green; }",
                "    .failure { color: red; }",
                "    .summary { margin-bottom: 20px; }",
                "  </style>",
                "</head>",
                "<body>",
                "  <h1>Test Results Summary</h1>",
                '  <div class="summary">',
                f"    <p>Total Tests: {summary['total_tests']}</p>",
                f"    <p>Successful: <span class=\"success\">{summary['successful']}</span></p>",
                f"    <p>Failed: <span class=\"failure\">{summary['failed']}</span></p>",
                f"    <p>Success Rate: {summary['success_rate'] * 100:.2f}%</p>",
                f"    <p>Start Time: {summary['start_time']}</p>",
                f"    <p>End Time: {summary['end_time']}</p>",
                f"    <p>Duration: {summary['duration']} seconds</p>",
                "  </div>",
                "  <h2>Test Results</h2>",
                "  <table>",
                "    <tr>",
                "      <th>Test Name</th>",
                "      <th>Result</th>",
                "      <th>Timestamp</th>",
                "    </tr>",
            ]

            for result in results:
                result_class = "success" if result.get("result", False) else "failure"
                result_text = "Pass" if result.get("result", False) else "Fail"

                html.append("    <tr>")
                test_name = escape(f"{result.get('test_name', '')}", quote=False)
                timestamp = escape(f"{result.get('timestamp', '')}", quote=False)
                html.append(f"      <td>{test_name}</td>")
                html.append(f'      <td class="{result_class}">{result_text}</td>')
                html.append(f"      <td>{timestamp}</td>")
                html.append("    </tr>")

            html.extend(["  </table>", "</body>", "</html>"])

            with open(output_path, "w", encoding="utf-8") as f:
                f.write("\n".join(html))

            self.logger.info("Exported test results to HTML: %s", output_path)
            return True
        except (OSError, ValueError, TypeError) as e:
            self.logger.error("Error exporting results to HTML: %s", e)
            return False

    def export_to_markdown(self, output_path: str) -> bool:
        """Export results to Markdown format.

        Args:
            output_path: Path to write the Markdown file

        Returns:
            bool: True if export successful, False otherwise
        """
        try:
            snapshot = self.aggregator.snapshot()
            summary = snapshot["summary"]
            results = snapshot["results"]

            md = [
                "# Test Results Summary\n",
                f"- Total Tests: {summary['total_tests']}",
                f"- Successful: {summary['successful']}",
                f"- Failed: {summary['failed']}",
                f"- Success Rate: {summary['success_rate'] * 100:.2f}%",
                f"- Start Time: {summary['start_time']}",
                f"- End Time: {summary['end_time']}",
                f"- Duration: {summary['duration']} seconds\n",
                "## Test Results\n",
                "| Test Name | Result | Timestamp |",
                "| --------- | ------ | --------- |",
            ]

            for result in results:
                result_text = "✅ Pass" if result.get("result", False) else "❌ Fail"
                # A bare | or a line break in a cell would end it, and a tag
                # would not show
                test_name = markdown_cell(result.get("test_name", ""))
                timestamp = markdown_cell(result.get("timestamp", ""))
                md.append(f"| {test_name} | {result_text} | {timestamp} |")

            with open(output_path, "w", encoding="utf-8") as f:
                f.write("\n".join(md))

            self.logger.info("Exported test results to Markdown: %s", output_path)
            return True
        except Exception as e:
            self.logger.error("Error exporting results to Markdown: %s", e)
            return False

    def export(self, format_type: str, output_path: str) -> bool:
        """Export results to the specified format.

        Args:
            format_type: Format to export to ('json', 'csv', 'html', 'md')
            output_path: Path to write the output file

        Returns:
            bool: True if export successful, False otherwise

        Raises:
            ValueError: If format_type is not supported
        """
        if format_type not in self.SUPPORTED_FORMATS:
            raise ValueError(f"Unsupported export format: {format_type}")

        if format_type == "json":
            return self.export_to_json(output_path)
        elif format_type == "csv":
            return self.export_to_csv(output_path)
        elif format_type == "html":
            return self.export_to_html(output_path)
        elif format_type == "md":
            return self.export_to_markdown(output_path)

        return False


class ResultsManager(IObserver):
    """Comprehensive test result observer combining collection, aggregation, and export.

    Implements ``IObserver`` to automatically collect ``TestResultEvent`` and
    ``EnhancedResultEvent`` instances from the event stream. Provides result
    categorization, callback registration, and multi-format export. Uses
    priority 10 for early result processing.

    Interested event types:
        ``test.result``, ``test.case.result``, ``test.suite.result``,
        ``enhanced.result``, and any prefixed variants.

    Attributes:
        aggregator: ``ResultAggregator`` for collecting and grouping results.
        exporter: ``ResultsExporter`` for file output in multiple formats.
        callbacks: Registered callbacks by event type (use ``"*"`` for wildcard).

    Example:
        Register callbacks for real-time result processing::

            mgr = ResultsManager(output_dir="./reports")
            mgr.register_callback("test.result", lambda e: print(e.test_name))
            mgr.register_callback("*", lambda e: log_result(e))
    """

    def __init__(self, output_dir: str = None):
        """Initialize a new ResultsManager.

        Args:
            output_dir: Directory for result exports (or None to use CWD)
        """
        self.logger = logging.getLogger("ResultsManager")
        self.output_dir = output_dir or os.getcwd()
        self.aggregator = ResultAggregator()
        self.exporter = ResultsExporter(self.aggregator)

        # Ensure output directory exists
        if not os.path.exists(self.output_dir):
            os.makedirs(self.output_dir)

        # Set of event types to process
        self.result_event_types = {
            "test.result",
            "test.case.result",
            "test.suite.result",
            "enhanced.result",
        }

        # Registered callbacks for result events
        self.callbacks: Dict[str, List[Callable]] = {}

    def on_event(self, event: Event):
        """Handle an event, specifically looking for test result events.

        Supports both legacy TestResultEvent and enhanced EnhancedResultEvent
        types, as well as converting generic events to result events.

        Args:
            event: The event to handle
        """
        event_type = event.get_type()

        # Check if this is a result event
        if isinstance(event, (TestResultEvent, EnhancedResultEvent)):
            self.aggregator.add_result(event)
            if isinstance(event, EnhancedResultEvent):
                self.logger.debug(
                    "Collected enhanced test result for test: %s with %d tags in category %s",
                    event.test_name,
                    len(event.tags),
                    event.category,
                )
            else:
                self.logger.debug("Collected test result for test: %s", event.test_name)

            self._trigger_callbacks(event_type, event)

        elif (
            event_type in self.result_event_types
            or event_type.startswith("test.result.")
            or event_type.startswith("enhanced.result.")
        ):
            # Try to convert generic event to result event
            try:
                data = event.data or {}
                test_name = data.get("test_name", "unknown")
                result = data.get("result", False)

                if event_type.startswith("enhanced.result."):
                    # Create an enhanced result event
                    category = data.get("category", "default")
                    tags = data.get("tags", [])
                    result_data = data.get("result_data")
                    metadata = data.get("metadata", {})

                    result_event = EnhancedResultEvent(
                        name=event_type.replace("enhanced.result.", ""),
                        test_name=test_name,
                        result=result,
                        result_data=result_data,
                        metadata=metadata,
                        tags=tags,
                        category=category,
                    )
                else:
                    # Create a standard test result event
                    result_event = TestResultEvent(
                        name=event_type.replace("test.result.", ""),
                        test_name=test_name,
                        result=result,
                        data=data,
                    )

                self.aggregator.add_result(result_event)
                self.logger.debug(
                    "Converted and collected result for test: %s", test_name
                )

                self._trigger_callbacks(event_type, result_event)

            except (ValueError, KeyError, AttributeError) as e:
                self.logger.error("Error processing result event: %s", e)

    def is_interested(self, event_type: str) -> bool:
        """Check if this observer is interested in an event type.

        Args:
            event_type: Type of event to check interest for

        Returns:
            bool: True if the observer is interested in events of this type
        """
        return (
            event_type in self.result_event_types
            or event_type.startswith("test.result.")
            or event_type.startswith("enhanced.result.")
        )

    def get_priority(self) -> int:
        """Get the priority for this observer.

        Returns:
            int: Observer priority (default: 10 for early result processing)
        """
        return 10

    def register_callback(self, event_type: str, callback: Union[Callable, None]):
        """Register a callback for a specific result event type.

        Args:
            event_type: Event type to register for
            callback: Callback function that takes a TestResultEvent or EnhancedResultEvent
        """
        if event_type not in self.callbacks:
            self.callbacks[event_type] = []

        self.callbacks[event_type].append(callback)

    def _trigger_callbacks(
        self, event_type: str, event: Union[TestResultEvent, EnhancedResultEvent]
    ):
        """Trigger registered callbacks for an event type.

        Args:
            event_type: Type of event that occurred
            event: The event that occurred
        """
        # Call exact match callbacks
        for callback in self.callbacks.get(event_type, []):
            try:
                callback(event)
            except Exception as e:
                self.logger.error("Error in result callback: %s", e)

        # Call wildcard callbacks
        for callback in self.callbacks.get("*", []):
            try:
                callback(event)
            except Exception as e:
                self.logger.error("Error in wildcard result callback: %s", e)

    def export_results(self, format_type: str, filename: str = None) -> str:
        """Export collected results to a file.

        A name generated from the clock is
        ``test_results_<timestamp>.<format_type>``, or, when that name is
        taken, the first free one of ``test_results_<timestamp>_2.<format_type>``
        and so on, so an export made after another does not write over it. Two
        observers that export into one folder at the same moment can still pick
        one name. A failed export may leave a partial file, which keeps its
        name. A file that already has the filename a caller gives is written
        over.

        Args:
            format_type: Format to export to ('json', 'csv', 'html', 'md')
            filename: Filename to use (or None for auto-generated name)

        Returns:
            str: Path to the exported file, or empty string on failure
        """
        if filename is None:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            stem = f"test_results_{timestamp}"
            filename = f"{stem}.{format_type}"
            number = 2
            while os.path.lexists(os.path.join(self.output_dir, filename)):
                filename = f"{stem}_{number}.{format_type}"
                number += 1

        output_path = os.path.join(self.output_dir, filename)

        if self.exporter.export(format_type, output_path):
            return output_path
        return ""

    def clear_results(self):
        """Clear all collected results."""
        self.aggregator.clear()

    def get_summary(self) -> Dict[str, Any]:
        """Get a summary of all test results.

        Returns:
            Dict[str, Any]: Result summary
        """
        return self.aggregator.get_summary()

    def get_all_results(self) -> List[Dict[str, Any]]:
        """Get all collected test results.

        Returns:
            List[Dict[str, Any]]: A new list of every result, taken under the
            aggregator's lock
        """
        return self.aggregator.get_all_results()

    def get_category_stats(self) -> Dict[str, Dict[str, int]]:
        """Get statistics by category.

        Returns:
            Dict[str, Dict[str, int]]: A copy of the map of categories to their
            success/failure counts, so a caller's change leaves the counts alone
        """
        return self.aggregator.get_category_stats()

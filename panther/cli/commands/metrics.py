"""Metrics Command.

Manage experiment and build metrics with enhanced user experience.
Reads real metrics data from experiment output directories.
"""

import contextlib
import csv
import json
import os
import re
import shlex
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import click
from termcolor import colored

from panther.cli.core.base import (
    error_message,
    featured_example,
    handle_errors,
    pass_context_and_setup_logging,
    warning_message,
)
from panther.core.metrics import MetricsDataLoader
from panther.core.metrics.data_loader import (
    UNREADABLE,
    is_experiment_dir_name,
    is_finite_number,
    printable_path,
    read_error_text,
    read_metric_number,
    read_section,
    unreadable_file_text,
)

# Printed after each hint to run with --enable-metrics: the config's
# top-level metrics section turns collection on too
_METRICS_SECTION_HINT = (
    "A config that sets metrics: {enabled: true} at its top level collects "
    "metrics too, into the experiment folder's metrics/."
)


def _info(msg: str) -> None:
    """Print an info message directly via click.echo (avoids logger-level filtering)."""
    click.echo(colored(f"  {msg}", "blue"))


def _success(msg: str) -> None:
    """Print a success message directly via click.echo (no logger-level filter)."""
    click.echo(colored(f"  {msg}", "green"))


def _ansi_c_quote(text: str) -> str:
    r"""Quote text in bash's ``$'...'`` form, each non-printable character escaped.

    bash and zsh read this form; a POSIX sh such as dash does not.

    Args:
        text: The text to quote.

    Returns:
        ``$'...'`` holding the text, with a backslash and a single quote
        escaped and each non-printable character written as the ``\xHH``
        escapes of its bytes in the file system's encoding, so that the shell
        reads back the file name's bytes whatever its locale.
    """
    parts = []
    for char in text:
        if char in "\\'":
            parts.append("\\" + char)
        elif char.isprintable():
            parts.append(char)
        else:
            parts.extend(f"\\x{byte:02x}" for byte in os.fsencode(char))
    return "$'" + "".join(parts) + "'"


def _shell_word(text: str) -> str:
    """Quote text so that it can be pasted into a shell as one word.

    Args:
        text: The text to quote.

    Returns:
        ``shlex.quote(text)`` when every character of the text is printable;
        otherwise the text in bash's ``$'...'`` form, so that no control
        character reaches the terminal or is dropped from the line.
    """
    if text.isprintable():
        return shlex.quote(text)
    return _ansi_c_quote(text)


def _shown_name(folder: Path) -> str:
    """Return a folder's name as the advice prints it.

    Args:
        folder: The folder.

    Returns:
        The name as it is when every character of it is printable; otherwise
        the name in bash's ``$'...'`` form.
    """
    name = folder.name
    return name if name.isprintable() else _ansi_c_quote(name)


def _experiment_name(folder: Path) -> str:
    """Return the name of an experiment's folder, however its path is written.

    Args:
        folder: The folder, which may be given as ``.`` or end with ``..``.

    Returns:
        The last part of its absolute path; a link keeps its own name.
    """
    return os.path.basename(os.path.abspath(folder))


def _shared_options(experiment_dir_help: str) -> Callable:
    """Give a command the --experiment-dir and --output-dir options.

    Args:
        experiment_dir_help: What --experiment-dir names, and what the command
            does without it.

    Returns:
        The decorator that adds both options.
    """

    def add_options(func: Callable) -> Callable:
        func = click.option(
            "--output-dir",
            type=click.Path(file_okay=False),
            default="outputs",
            help="Root output directory (default: outputs)",
        )(func)
        return click.option(
            "--experiment-dir",
            type=click.Path(exists=True),
            default=None,
            help=experiment_dir_help,
        )(func)

    return add_options


# For the commands that read one experiment
_one_experiment_options = _shared_options(
    "Experiment directory to read metrics from (default: the experiment that "
    "started last among those with metrics)"
)


def _how_to_read(folder: Path) -> str:
    """Say how to read a skipped folder's metrics, or why they cannot be read.

    Args:
        folder: A folder holding a ``metrics/metrics.json``.

    Returns:
        The end of the folder's advice line. One that ends with the path has
        no full stop, which would be pasted into the shell with the path.
    """
    _, error = MetricsDataLoader.read_metrics_file(folder)
    if error is not None:
        reason = read_error_text(error)
        return f"its metrics/metrics.json could not be read: {reason}."
    return f"read them with --experiment-dir {_shell_word(str(folder))}"


def _how_to_clear(folder: Path) -> str:
    """Say how to clear a skipped folder's metrics.

    Args:
        folder: A folder holding a ``metrics/metrics.json``.

    Returns:
        The end of the folder's advice line, which is the path without a full
        stop, as in :func:`_how_to_read`.
    """
    return f"clear them with --experiment-dir {_shell_word(str(folder))}"


def _name_folders_left_out(
    loader: MetricsDataLoader, advice: Callable[[Path], str]
) -> None:
    """Name each skipped folder that holds metrics, then each that did not open.

    Args:
        loader: The loader of the output folder that was searched.
        advice: Gives the end of a skipped folder's line.
    """
    for folder in loader.find_skipped_folders_with_metrics():
        _info(
            f"{_shown_name(folder)} is not named by start time, so its "
            f"metrics were skipped; {advice(folder)}"
        )
    for folder in loader.find_unreadable_folders():
        _info(
            f"{_shown_name(folder)} could not be opened, so it was not "
            "searched for metrics."
        )


def _say_no_experiment_has_metrics(loader: MetricsDataLoader) -> None:
    """Say that no experiment with metrics was found, with the advice.

    The advice also names each folder the search skipped that holds metrics,
    with the ``--experiment-dir`` option that reads it or the reason it cannot
    be read, and then each folder it could not open. A latest experiment folder
    that could not be opened is not said to have no ``metrics/metrics.json``.

    Args:
        loader: The loader of the output folder that was searched.
    """
    root = loader.output_dir
    latest = loader.find_latest_experiment()
    if latest is None:
        warning_message(f"No experiment directories with metrics found in {root}")
    else:
        warning_message(f"No experiment with metrics found in {root}")
        if latest not in loader.find_unreadable_folders():
            _info(
                f"Latest experiment {latest.name} has no metrics/metrics.json "
                "(it ran without metrics, its cleanup has not exported "
                "them, or they were removed)."
            )
    _info("Run experiments with --enable-metrics to collect data.")
    _info(_METRICS_SECTION_HINT)
    _name_folders_left_out(loader, _how_to_read)


def _say_it_has_no_metrics(exp_path: Path) -> None:
    """Say that an experiment has no ``metrics/metrics.json``, with the advice."""
    warning_message(f"No metrics data found in {exp_path}/metrics/")
    _info("Run experiments with --enable-metrics to collect data.")
    _info(_METRICS_SECTION_HINT)


def _load_or_fail(experiment_dir, output_dir):
    """Load metrics data, or print advice when there is none.

    When auto-discovery finds no experiment with metrics, the advice also names
    each folder it skipped that holds metrics, with the ``--experiment-dir``
    option that reads it or the reason it cannot be read, and then each folder
    it could not open. A latest experiment folder that could not be opened is
    not said to have no ``metrics/metrics.json``. Each hint to run with
    ``--enable-metrics`` is followed by one saying that a top-level
    ``metrics: {enabled: true}`` in the config collects metrics too, into the
    experiment folder's ``metrics/``. A metrics.json that is there and cannot be
    read is named with the reason instead, without a hint.

    Args:
        experiment_dir: The ``--experiment-dir`` option's value, or None.
        output_dir: The ``--output-dir`` option's value.

    Returns:
        ``(data, exp_path, loader)``, or ``(None, None, None)`` after printing
        the advice or naming a file that is not JSON, whose top level is not an
        object, or that cannot be opened.

    Raises:
        click.ClickException: The metrics.json cannot be read for another
            reason, such as an encoding that is not UTF-8.
        OSError: The output folder cannot be searched, or the file cannot be
            looked up.
    """
    loader = MetricsDataLoader(output_dir=Path(output_dir))
    if experiment_dir:
        exp_path = Path(experiment_dir)
    else:
        exp_path = next(iter(loader.find_experiments_with_metrics()), None)

    if exp_path is None:
        _say_no_experiment_has_metrics(loader)
        return None, None, None

    data, error = loader.read_metrics_file(exp_path)
    if error is not None:
        problem = unreadable_file_text(exp_path, error)
        # The command ends with status 0 when the file is not JSON, is no object
        # (a TypeError) or cannot be opened, and with status 1 on any other error
        if not isinstance(error, (json.JSONDecodeError, TypeError, OSError)):
            raise click.ClickException(problem) from error
        warning_message(problem)
        return None, None, None
    if data is None:
        _say_it_has_no_metrics(exp_path)
        return None, None, None
    return data, exp_path, loader


# -- list_metrics helpers --


def _filter_metrics(
    available: List[Dict[str, Any]], filter_pattern: str
) -> Optional[List[Dict[str, Any]]]:
    """Apply regex filter to metrics list. Returns None on regex error."""
    try:
        return [m for m in available if re.search(filter_pattern, m["name"])]
    except re.error as e:
        error_message(f"Invalid filter pattern '{filter_pattern}': {e}")
        return None


def _display_metrics_by_category(available: List[Dict[str, Any]]) -> int:
    """Group metrics by category and display them. Returns category count."""
    categories: Dict[str, list] = {}
    for metric in available:
        cat = metric["category"]
        if cat not in categories:
            categories[cat] = []
        categories[cat].append(metric)

    for category, cat_metrics in categories.items():
        click.echo(colored(f"  {category.title()} Metrics:", "cyan"))
        for metric in cat_metrics:
            count = metric["count"]
            has_samples = count == UNREADABLE or count > 0
            samples_info = f" ({count} samples)" if has_samples else ""
            click.echo(f"    {metric['name']}{samples_info}")
        click.echo()

    return len(categories)


def _show_list(
    data: Dict[str, Any],
    exp_path: Path,
    loader: MetricsDataLoader,
    filter_pattern: Optional[str] = None,
) -> None:
    """Print an experiment's metrics by category, as ``metrics list`` does."""
    available = loader.get_available_metrics(data)

    if filter_pattern:
        available = _filter_metrics(available, filter_pattern)
        if available is None:
            return

    if not available:
        if filter_pattern:
            warning_message(f"No metrics found matching filter: {filter_pattern}")
        else:
            warning_message("No metrics data in this experiment.")
        return

    click.echo(colored(f"Metrics from: {exp_path.name}", "blue", attrs=["bold"]))
    click.echo()

    cat_count = _display_metrics_by_category(available)
    _success(f"Found {len(available)} metric(s) across {cat_count} category(ies)")


# -- show helpers --


def _format_metric_entry(entry: Dict[str, Any], metric_name: str) -> None:
    """Display a single metric entry with timestamp, label, value formatting."""
    ts = entry.get("timestamp")
    val = entry.get("value")
    entry_type = entry.get("type") or entry.get("source", "")
    display_name = entry.get("name", "")
    ts_str = ""
    if ts and isinstance(ts, (int, float)):
        ts_str = f"{datetime.fromtimestamp(ts).strftime('%H:%M:%S')} "

    label = ""
    if display_name and display_name != metric_name:
        label = f"{display_name}: "

    if isinstance(val, dict):
        click.echo(f"    {label}{ts_str}[{entry_type}]")
        for k, v in val.items():
            if isinstance(v, float):
                click.echo(f"      {k}: {v:.4f}")
            else:
                click.echo(f"      {k}: {v}")
    elif isinstance(val, float):
        click.echo(f"    {label}{ts_str}{val:.4f}  [{entry_type}]")
    else:
        click.echo(f"    {label}{ts_str}{val}  [{entry_type}]")


# -- export helpers --


# The fields of the resource, phase and error sections that hold a count, a time,
# an average or a peak. A success rate is none: an older file has negative ones.
_FIGURE_FIELDS = frozenset(
    ("average", "peak", "total_time", "count", "errors", "total_errors")
)


def _csv_value(section: Dict[str, Any], name: str, is_figure: bool) -> Any:
    """Return a value as the CSV export writes it.

    Args:
        section: The mapping that holds the value.
        name: The value's key.
        is_figure: Whether it is a count, a time, an average or a peak.

    Returns:
        "n/a", which a spreadsheet does not read as 0, for an unreadable figure
        and for any other number that is not finite; otherwise the value.
    """
    if is_figure:
        return read_metric_number(section, name)
    value = section[name]
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    return UNREADABLE if is_number and not is_finite_number(value) else value


def _build_csv_rows(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Flatten metrics data into a list of CSV-compatible row dicts.

    An unreadable count, time, average or peak is written as "n/a". A section
    that is not a mapping has no row.
    """
    rows: List[Dict[str, Any]] = []
    _append_timing_rows(rows, read_section(data, "timing_metrics") or {})
    _append_raw_metric_rows(rows, data.get("raw_metrics", {}))
    _append_nested_section_rows(rows, data.get("resource_metrics", {}), "resource")
    _append_nested_section_rows(rows, data.get("phase_metrics", {}), "phase")
    _append_scalar_rows(rows, data.get("error_metrics", {}), "error")
    return rows


def _append_timing_rows(rows: list, timing: Dict[str, Any]) -> None:
    for name in timing:
        value = _csv_value(timing, name, is_figure=True)
        rows.append({"metric": name, "value": value, "type": "timing"})


def _append_raw_metric_rows(rows: list, raw: Any) -> None:
    if not isinstance(raw, dict):
        return
    for section in ("counters", "gauges", "histograms"):
        values = read_section(raw, section) or {}
        for name, value in values.items():
            is_counter = section == "counters"
            if isinstance(value, list) and not is_counter:
                shown = len(value)
            else:
                shown = _csv_value(values, name, is_figure=is_counter)
            rows.append({"metric": name, "value": shown, "type": section})


def _append_nested_section_rows(rows: list, section_data: Any, type_label: str) -> None:
    """Flatten nested dict-of-dict sections (resource_metrics, phase_metrics)."""
    if not isinstance(section_data, dict):
        return
    for name, stats in section_data.items():
        if isinstance(stats, dict):
            for field, value in stats.items():
                is_figure = field in _FIGURE_FIELDS
                if is_figure or not isinstance(value, (dict, list)):
                    rows.append(
                        {
                            "metric": f"{name}.{field}",
                            "value": _csv_value(stats, field, is_figure),
                            "type": type_label,
                        }
                    )


def _append_scalar_rows(rows: list, section_data: Any, type_label: str) -> None:
    """Flatten top-level scalar values (error_metrics)."""
    if not isinstance(section_data, dict):
        return
    for name, value in section_data.items():
        if name == "error_categories":  # a mapping has no row, and others no place
            continue
        is_figure = name in _FIGURE_FIELDS
        if is_figure or isinstance(value, (int, float, str, bool)):
            shown = _csv_value(section_data, name, is_figure)
            rows.append({"metric": name, "value": shown, "type": type_label})


def _export_json(data: Dict[str, Any], output_path: Path) -> None:
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _export_csv(data: Dict[str, Any], output_path: Path) -> None:
    rows = _build_csv_rows(data)
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["metric", "value", "type"])
        writer.writeheader()
        writer.writerows(rows)


def _export_txt(
    data: Dict[str, Any], exp_path: Path, loader: MetricsDataLoader, output_path: Path
) -> None:
    summary_data = loader.get_summary(data)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write("PANTHER Metrics Export\n")
        f.write("=" * 40 + "\n")
        f.write(f"Source: {exp_path.name}\n\n")
        for key, value in summary_data.items():
            f.write(f"{key}: {value}\n")


# -- backup helpers --


def _find_backup_sources(
    experiment_dir: Optional[str], loader: MetricsDataLoader
) -> Tuple[List[Path], Dict[str, str]]:
    """Find the experiments to back up, and say what the search left out.

    Args:
        experiment_dir: The ``--experiment-dir`` option's value, or None.
        loader: The loader of the output folder to search without that option.

    Returns:
        The folders of the experiments that have a ``metrics/metrics.json``, and
        the experiments whose folder could not be opened, by name, with the
        reason. When there is no such folder, the advice has been printed.

    Raises:
        OSError: The output folder cannot be searched, or the file of the named
            experiment cannot be looked up.
    """
    if experiment_dir:
        folder = Path(experiment_dir)
        if (folder / "metrics" / "metrics.json").exists():
            return [folder], {}
        _say_it_has_no_metrics(folder)
        return [], {}
    folders = loader.find_experiments_with_metrics()
    if folders:
        _name_folders_left_out(loader, _how_to_read)
    else:
        _say_no_experiment_has_metrics(loader)
    return folders, {
        folder.name: "the folder could not be opened"
        for folder in loader.find_unreadable_folders()
        if is_experiment_dir_name(folder.name)
    }


def _backup_part(folder: Path) -> Tuple[Optional[str], Optional[Exception]]:
    """Read one experiment's metrics as the text of its part of a backup.

    Args:
        folder: The experiment's folder.

    Returns:
        ``(text, None)``, the metrics as ``export`` writes them to JSON; or
        ``(None, error)`` when they cannot be read or written as JSON.
    """
    try:
        data, error = MetricsDataLoader.read_metrics_file(folder)
        if error is not None:
            return None, error
        if data is None:  # removed since the search found it
            return None, FileNotFoundError("it is no longer there")
        return json.dumps(data, indent=2), None
    except (OSError, RecursionError) as error:
        return None, error


def _metrics_folders(
    experiment_dir: Optional[str], loader: MetricsDataLoader
) -> List[Path]:
    """List the metrics folders that ``clear`` may delete, whether or not they exist.

    Args:
        experiment_dir: The ``--experiment-dir`` option's value, or None.
        loader: The loader of the output folder.

    Returns:
        The ``metrics`` folder of each experiment of the output folder and of
        the named one, with links resolved.
    """
    try:
        names = os.listdir(loader.output_dir)
    except OSError:  # clear finds no experiment in it either
        names = []
    experiments = [loader.output_dir / n for n in names if is_experiment_dir_name(n)]
    if experiment_dir:
        experiments.append(Path(experiment_dir))
    return [Path(os.path.realpath(folder / "metrics")) for folder in experiments]


def _check_backup_place(output_path: Path, metrics_folders: List[Path]) -> None:
    """Refuse a place where a backup could not be saved or would not be safe.

    Args:
        output_path: Where the backup is to be saved, with links resolved.
        metrics_folders: The folders that ``clear`` may delete.

    Raises:
        click.ClickException: The place is inside one of ``metrics_folders``;
            something other than a file is there, such as a folder, a device or
            a pipe; or the user may not write to the file or to its folder.
    """
    shown = printable_path(output_path)
    for folder in metrics_folders:
        if folder in output_path.parents:
            raise click.ClickException(
                f"{shown} is inside an experiment's metrics folder, which 'panther "
                "metrics clear' deletes. Name another place with --output"
            )
    if os.path.exists(output_path) and not os.path.isfile(output_path):
        raise click.ClickException(f"{shown} is there and is not a file")
    if os.path.exists(output_path) and not os.access(output_path, os.W_OK):
        raise click.ClickException(f"{shown} may not be written to")
    folder = output_path.parent
    if os.path.isdir(folder) and not os.access(folder, os.W_OK | os.X_OK):
        # The backup is first written beside its place
        raise click.ClickException(
            f"The folder {printable_path(folder)} may not be written to"
        )


def _write_backup(
    folders: List[Path], not_saved: Dict[str, str], output_path: Path
) -> Tuple[List[str], bool]:
    """Write the metrics of several experiments into one JSON file.

    The experiments are read one after the other, so that only one is in memory
    at a time. The backup is written to a file beside ``output_path`` and takes
    its name once it is whole, so a backup that fails or is interrupted leaves
    an earlier file as it was; only a killed one leaves the file beside it. One
    that leaves an experiment out does not replace an earlier file either, which
    may hold that experiment's metrics.

    Args:
        folders: The experiments' folders, each of another name.
        not_saved: The experiments left out so far, by name, with the reason.
            Each one whose metrics cannot be read is named and added.
        output_path: Where the backup is saved.

    Returns:
        The names of the experiments in the backup, and whether it was saved.

    Raises:
        OSError: The backup could not be written.
    """
    saved: List[str] = []
    output_path.parent.mkdir(parents=True, exist_ok=True)
    side_file = output_path.parent / f".metrics_backup.{uuid.uuid4().hex}.tmp"
    try:
        with open(side_file, "x", encoding="utf-8") as f:
            f.write('{\n"experiments": {')
            for folder in folders:
                name = _experiment_name(folder)
                text, error = _backup_part(folder)
                if error is not None:
                    warning_message(unreadable_file_text(folder, error))
                    not_saved[name] = read_error_text(error)
                    continue
                f.write("," if saved else "")
                f.write(f"\n{json.dumps(name)}: {text}")
                saved.append(name)
            f.write(f'\n}},\n"not_saved": {json.dumps(not_saved, indent=2)}\n}}\n')
        replaces = output_path.exists()
        if not saved or (not_saved and replaces):
            return saved, False
        if replaces:
            shutil.copymode(output_path, side_file)
        os.replace(side_file, output_path)
        return saved, True
    finally:
        # Gone when it took the backup's name; a failed removal must not
        # replace the write's own error
        with contextlib.suppress(OSError):
            side_file.unlink()


# -- clear helpers --


def _find_clear_targets(
    experiment_dir: Optional[str], loader: MetricsDataLoader
) -> List[Path]:
    """Locate metrics directories to clear."""
    if experiment_dir:
        candidate = Path(experiment_dir) / "metrics"
        return [candidate] if candidate.exists() else []
    experiments = loader.find_experiments_with_metrics()
    return [exp / "metrics" for exp in experiments]


# -- summary display helpers --


def _display_summary_export_info(summary_data: Dict[str, Any]) -> None:
    if "export_timestamp" in summary_data:
        click.echo(colored("  Export Info:", "cyan", attrs=["bold"]))
        click.echo(f"    Exported at: {summary_data['export_timestamp']}")
        click.echo()


def _display_summary_overview(summary_data: Dict[str, Any]) -> None:
    has_overview = any(
        k in summary_data
        for k in ("total_experiments", "total_test_cases", "error_count")
    )
    if not has_overview:
        return
    click.echo(colored("  Overview:", "cyan", attrs=["bold"]))
    if "total_experiments" in summary_data:
        click.echo(f"    Total experiments: {summary_data['total_experiments']}")
    if "successful_experiments" in summary_data:
        click.echo(f"    Successful: {summary_data['successful_experiments']}")
    if "failed_experiments" in summary_data:
        click.echo(f"    Failed: {summary_data['failed_experiments']}")
    if "total_test_cases" in summary_data:
        click.echo(f"    Test cases: {summary_data['total_test_cases']}")
    if "total_execution_time" in summary_data:
        click.echo(f"    Total execution time: {summary_data['total_execution_time']}")
    if "error_count" in summary_data:
        click.echo(f"    Error count: {summary_data['error_count']}")
    click.echo()


def _display_summary_timing(summary_data: Dict[str, Any]) -> None:
    if "timing_metric_count" in summary_data:
        click.echo(colored("  Timing:", "cyan", attrs=["bold"]))
        click.echo(f"    Metric count: {summary_data['timing_metric_count']}")
        click.echo(f"    Total: {summary_data.get('total_timing', 'N/A')}")
        click.echo()


def _display_summary_resources(
    summary_data: Dict[str, Any], has_sample_count: bool
) -> None:
    """Print the Resources block when it has a figure of the file to show.

    Args:
        summary_data: What ``get_summary`` gave.
        has_sample_count: Whether the file holds a sample count, readable or
            not; without one, ``summary_data`` counts 0 samples.
    """
    has_usage = any(
        k in summary_data for k in ("avg_cpu", "peak_cpu", "avg_memory", "peak_memory")
    )
    if not has_usage and not has_sample_count:
        return
    click.echo(colored("  Resources:", "cyan", attrs=["bold"]))
    if "avg_cpu" in summary_data:
        click.echo(f"    Avg CPU: {summary_data['avg_cpu']}")
    if "peak_cpu" in summary_data:
        click.echo(f"    Peak CPU: {summary_data['peak_cpu']}")
    if "avg_memory" in summary_data:
        click.echo(f"    Avg Memory: {summary_data['avg_memory']}")
    if "peak_memory" in summary_data:
        click.echo(f"    Peak Memory: {summary_data['peak_memory']}")
    if "resource_samples" in summary_data:
        click.echo(f"    Samples: {summary_data['resource_samples']}")
    click.echo()


def _display_summary_errors(summary_data: Dict[str, Any]) -> None:
    total_errors = summary_data.get("total_errors", 0)
    categories = summary_data.get("error_categories", {})
    if UNREADABLE in (total_errors, *categories.values()) or total_errors > 0:
        click.echo(colored("  Errors:", "cyan", attrs=["bold"]))
        click.echo(f"    Total: {total_errors}")
        for cat, count in categories.items():
            click.echo(f"    {cat}: {count}")
        click.echo()


def _show_summary(
    data: Dict[str, Any], exp_path: Path, loader: MetricsDataLoader
) -> None:
    """Print an experiment's summary report, as ``metrics summary`` does."""
    summary_data = loader.get_summary(data)

    click.echo(colored("Metrics Summary Report", "blue", attrs=["bold"]))
    click.echo(colored("=" * 60, "blue"))
    click.echo(colored(f"Experiment: {exp_path.name}", "blue"))
    click.echo()

    _display_summary_export_info(summary_data)
    _display_summary_overview(summary_data)
    _display_summary_timing(summary_data)
    resource = read_section(data, "resource_metrics") or {}
    _display_summary_resources(summary_data, "samples_count" in resource)
    _display_summary_errors(summary_data)

    _success("Summary generated")


# ========== Commands ==========


@featured_example("panther metrics list")
@click.group()
def metrics():
    """Manage and analyze PANTHER metrics data.

    Reads real metrics collected during experiment execution.

    Without --experiment-dir, list, show, export, summary and quick read one
    experiment, the one that started last among those with metrics; backup saves
    the metrics of every experiment, and clear deletes those of every experiment.

    \b
    Examples:

    \b
        panther metrics list                    # List available metrics
        panther metrics show --metric cpu       # Show specific metric
        panther metrics export --format csv     # Export to CSV
        panther metrics summary                 # Generate summary
    """  # noqa: D301


@metrics.command("list")
@click.option(
    "--filter",
    "filter_pattern",
    type=str,
    help="Filter metrics by name pattern (regex supported)",
)
@_one_experiment_options
@handle_errors
@pass_context_and_setup_logging
def list_metrics(_ctx, filter_pattern, experiment_dir, output_dir):
    """List the available metrics of one experiment.

    Shows metrics organized by category with optional filtering.

    Reads one experiment: among those in the output directory that have
    metrics, the one that started last, by the start time in its folder's
    name. --experiment-dir names another.

    \b
    Examples:

    \b
        panther metrics list                     # List all metrics
        panther metrics list --filter cpu       # Filter by 'cpu'
        panther metrics list --filter "mem.*"   # Regex filter for memory metrics
    """  # noqa: D301
    data, exp_path, loader = _load_or_fail(experiment_dir, output_dir)
    if data is not None:
        _show_list(data, exp_path, loader, filter_pattern)


@metrics.command()
@click.option("--metric", type=str, help="Specific metric name to show")
@click.option(
    "--limit",
    type=int,
    default=10,
    help="Limit number of values shown per metric (default: 10)",
)
@_one_experiment_options
@handle_errors
@pass_context_and_setup_logging
def show(_ctx, metric, limit, experiment_dir, output_dir):
    """Display one experiment's metrics with values and timestamps.

    Reads one experiment: among those in the output directory that have
    metrics, the one that started last, by the start time in its folder's
    name. --experiment-dir names another.

    \b
    Examples:

    \b
        panther metrics show                        # Show all metrics
        panther metrics show --metric cpu_usage    # Show specific metric
        panther metrics show --limit 5             # Limit to 5 values per metric
    """  # noqa: D301
    data, exp_path, loader = _load_or_fail(experiment_dir, output_dir)
    if data is None:
        return

    if metric:
        metrics_to_show = [metric]
    else:
        available = loader.get_available_metrics(data)
        if read_section(data, "error_metrics") is None:
            # The list counts such a section as "n/a"; it has no value to show
            available = [m for m in available if m["category"] != "error"]
        metrics_to_show = [m["name"] for m in available]

    if not metrics_to_show:
        warning_message("No metrics available to show.")
        return

    click.echo(colored(f"Metrics from: {exp_path.name}", "blue", attrs=["bold"]))
    click.echo()

    for metric_name in metrics_to_show:
        values = loader.get_metric_values(data, metric_name, limit=limit)
        click.echo(colored(f"  {metric_name}:", "cyan", attrs=["bold"]))
        if not values:
            click.echo("    No data points found")
            click.echo()
            continue
        for entry in values:
            _format_metric_entry(entry, metric_name)
        click.echo()

    _success("Metrics data displayed")


@metrics.command()
@click.option(
    "--output",
    type=click.Path(),
    help="Output file path (default: metrics_export_<timestamp>.<format>)",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "csv", "txt"]),
    default="json",
    help="Export format (default: json)",
)
@_one_experiment_options
@handle_errors
@pass_context_and_setup_logging
def export(_ctx, output, fmt, experiment_dir, output_dir):
    """Export one experiment's metrics to various file formats.

    Reads one experiment: among those in the output directory that have
    metrics, the one that started last, by the start time in its folder's
    name. --experiment-dir names another.

    \b
    Supported Formats:
    * json: Structured JSON format (default)
    * csv: Comma-separated values for spreadsheets
    * txt: Human-readable text format

    \b
    Examples:

    \b
        panther metrics export                          # Export to JSON with auto-name
        panther metrics export --format csv            # Export to CSV
        panther metrics export --output metrics.json   # Custom output file
    """  # noqa: D301
    data, exp_path, loader = _load_or_fail(experiment_dir, output_dir)
    if data is None:
        return

    if not output:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output = f"metrics_export_{timestamp}.{fmt}"

    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    _info(f"Exporting metrics to {fmt.upper()} format...")

    if fmt == "json":
        _export_json(data, output_path)
    elif fmt == "csv":
        _export_csv(data, output_path)
    else:
        _export_txt(data, exp_path, loader, output_path)

    name = _shown_name(Path(_experiment_name(exp_path)))
    _success(f"Metrics of {name} exported to: {output_path.absolute()}")
    size_kb = output_path.stat().st_size / 1024
    _info(f"File size: {size_kb:.1f} KB")


@metrics.command()
@click.option("--force", is_flag=True, help="Clear without confirmation prompt")
@_shared_options(
    "Experiment directory to clear the metrics of (default: every experiment "
    "with metrics)"
)
@handle_errors
@pass_context_and_setup_logging
def clear(_ctx, force, experiment_dir, output_dir):
    """Clear stored metrics data from experiment directories.

    Deletes the metrics folder, CSV tables included, of every experiment in the
    output directory that has metrics, unless --experiment-dir names one.

    \b
    Examples:

    \b
        panther metrics clear           # Interactive clear with confirmation
        panther metrics clear --force   # Force clear without prompts
    """  # noqa: D301
    loader = MetricsDataLoader(output_dir=Path(output_dir))
    targets = _find_clear_targets(experiment_dir, loader)

    if not targets:
        warning_message("No metrics data found to clear.")
        if not experiment_dir:
            _name_folders_left_out(loader, _how_to_clear)
        return

    click.echo(f"Found metrics in {len(targets)} experiment(s):")
    for t in targets:
        click.echo(f"  {t}")

    if not force:
        if not click.confirm(
            colored(f"Delete metrics from {len(targets)} experiment(s)?", "yellow")
        ):
            _info("Clear operation cancelled")
            return

    deleted_count = 0
    for metrics_dir in targets:
        if metrics_dir.exists() and metrics_dir.is_dir():
            shutil.rmtree(metrics_dir)
            deleted_count += 1

    _success(f"Cleared metrics from {deleted_count} experiment(s)")


@metrics.command()
@_one_experiment_options
@handle_errors
@pass_context_and_setup_logging
def summary(_ctx, experiment_dir, output_dir):
    """Generate and display one experiment's metrics summary.

    Reads one experiment: among those in the output directory that have
    metrics, the one that started last, by the start time in its folder's
    name. --experiment-dir names another.

    \b
    Examples:

    \b
        panther metrics summary    # Show complete metrics summary
    """  # noqa: D301
    data, exp_path, loader = _load_or_fail(experiment_dir, output_dir)
    if data is not None:
        _show_summary(data, exp_path, loader)


@metrics.command("quick")
@_one_experiment_options
@handle_errors
@pass_context_and_setup_logging
def quick_overview(_ctx, experiment_dir, output_dir):
    """Quick metrics overview of one experiment (list + summary).

    Convenience command that shows both available metrics
    and a summary in one operation.

    Reads one experiment: among those in the output directory that have
    metrics, the one that started last, by the start time in its folder's
    name. --experiment-dir names another.
    """
    data, exp_path, loader = _load_or_fail(experiment_dir, output_dir)
    if data is None:
        return

    _show_list(data, exp_path, loader)
    click.echo()
    _show_summary(data, exp_path, loader)


@metrics.command("backup")
@click.option(
    "--output",
    type=click.Path(),
    help="Backup file path (default: metrics_backup_<timestamp>.json)",
)
@_shared_options(
    "Experiment directory to save the metrics of (default: every experiment "
    "with metrics)"
)
@handle_errors
@pass_context_and_setup_logging
def backup(_ctx, output, experiment_dir, output_dir):
    """Save the metrics of every experiment in one JSON file.

    Saves the metrics/metrics.json of every experiment in the output directory,
    or of the one that --experiment-dir names. The file holds each under
    "experiments", by its folder's name. A folder that holds metrics and is not
    named by a start time is not saved, but named.

    The CSV tables beside metrics.json are not saved, though 'panther metrics
    clear' deletes them too, and no command puts a backup back.

    An experiment whose metrics cannot be read is named, on the screen and
    under "not_saved" in the file, and the command ends with status 1. Such a
    backup does not replace a file that is already there; a complete one does.
    """
    loader = MetricsDataLoader(output_dir=Path(output_dir))
    folders, not_saved = _find_backup_sources(experiment_dir, loader)
    if not folders and not not_saved:
        warning_message("No backup created - no metrics data available")
        return

    if not output:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output = f"metrics_backup_{timestamp}.json"
    # A link is followed, so that the backup replaces the file, not the link
    output_path = Path(os.path.realpath(output))
    shown = printable_path(Path(output))
    saved: List[str] = []
    written = False
    if folders:
        _check_backup_place(output_path, _metrics_folders(experiment_dir, loader))
        _info(f"Creating metrics backup: {shown}")
        saved, written = _write_backup(folders, not_saved, output_path)

    if not saved:
        raise click.ClickException(
            "No backup created: the metrics of no experiment could be read"
        )
    left_out = f"{len(not_saved)} experiment(s), named above"
    if not written:
        raise click.ClickException(
            f"No backup created: it would leave out {left_out}, and {shown} is "
            "already there and may hold their metrics. Name another file with "
            "--output"
        )
    if not_saved:
        warning_message(f"Incomplete backup created: {shown}")
    else:
        _success(f"Backup created: {shown}")
    _info(f"It holds the metrics of {len(saved)} experiment(s):")
    for name in saved:
        _info(f"  {_shown_name(Path(name))}")
    _info(f"File size: {output_path.stat().st_size / 1024:.1f} KB")
    if not_saved:
        raise click.ClickException(
            f"The backup is incomplete: it leaves out {left_out}"
        )


if __name__ == "__main__":
    metrics()

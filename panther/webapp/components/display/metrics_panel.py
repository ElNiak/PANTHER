"""Metrics panel component for the experiment detail dialog."""

import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

from nicegui import ui

from panther.webapp.components.display.stat_cards import stat_card
from panther.webapp.components.status.error_boundary import error_boundary

logger = logging.getLogger(__name__)


def metrics_panel(results_svc: Any, exp_path: str) -> None:
    """Render the Metrics tab content for an experiment.

    Shows summary cards, timing breakdown, resource usage, and error analysis
    from ``metrics/metrics.json`` in the experiment folder, which a run writes
    when it is given ``--enable-metrics`` or its config sets a top-level
    ``metrics: {enabled: true}``. Without the file, one card names both ways to
    get one; for a file that cannot be read, it names the file and the reason.
    """
    data = results_svc.get_metrics_data(exp_path)
    if data is None:
        with ui.card().classes("w-full q-pa-lg"):
            ui.icon("info", size="xl").classes("text-grey-5")
            ui.label("No metrics data available").classes("text-h6 text-grey-7")
            ui.label(
                results_svc.get_metrics_error(exp_path)
                or "Run the experiment with --enable-metrics, or with "
                "metrics: {enabled: true} at the top level of its config, to "
                "collect performance data in the experiment folder's metrics/."
            ).classes("text-caption text-grey-6")
        return

    _render_summary_section(data)
    _render_timing_section(data)
    _render_resource_section(data)
    _render_insights_section(data)


def _render_summary_section(data: dict) -> None:
    """Overview row: one stat card per summary figure of the experiment."""
    with error_boundary("Summary"):
        from panther.core.metrics import MetricsDataLoader

        with ui.row().classes("w-full gap-4 q-mb-md"):
            for card in MetricsDataLoader.get_stat_cards(data):
                stat_card(card["title"], str(card["value"]), color=card["color"])


def _split_readable(figures: Dict[str, Any]) -> Tuple[Dict[str, float], List[str]]:
    """Tell the figures a chart or a table can show from the unreadable ones.

    Args:
        figures: Counts or times, by name.

    Returns:
        The readable figures, as floats, since the page's JSON holds no integer
        above 64 bits, and the names of the others, both in the order given.
    """
    from panther.core.metrics.data_loader import UNREADABLE, read_metric_number

    read = {name: read_metric_number(figures, name) for name in figures}
    readable = {n: float(value) for n, value in read.items() if value != UNREADABLE}
    return readable, [name for name in read if name not in readable]


def _name_left_out(names: Iterable[str]) -> None:
    """Name what a chart leaves out as "n/a", one line each, under the chart."""
    from panther.core.metrics.data_loader import UNREADABLE

    for name in names:
        ui.label(f"{name}: {UNREADABLE}").classes("text-caption text-grey-6")


def _render_timing_section(data: dict) -> None:
    """Timing breakdown: stat card + phase bar chart + operation table.

    The table shows an unreadable timing as "n/a", below the others. The chart
    leaves out a phase whose time is unreadable and names it below. An
    unreadable success rate makes its phase's bar grey.
    """
    with error_boundary("Timing Breakdown"):
        from panther.core.metrics.data_loader import UNREADABLE, is_finite_number

        timing = data.get("timing_metrics", {})
        phase_metrics = data.get("phase_metrics", {})

        # Stat cards
        timing_count = len(timing) if isinstance(timing, dict) else 0
        with ui.row().classes("w-full gap-4 q-mb-md"):
            stat_card("Timing Metrics", str(timing_count), icon="speed", color="blue")

        # Phase duration bar chart
        if isinstance(phase_metrics, dict):
            phase_times, unreadable_phases = _split_readable(
                {
                    k: v["total_time"]
                    for k, v in phase_metrics.items()
                    if isinstance(v, dict) and "total_time" in v
                }
            )
            active_phases = {k: t for k, t in phase_times.items() if t > 0}
            if active_phases or unreadable_phases:
                ui.label("Phase Durations").classes("text-subtitle2 q-mt-md q-mb-sm")
            if active_phases:
                names = list(active_phases.keys())
                times = list(active_phases.values())
                success_rates = [
                    phase_metrics[k].get("success_rate", 1.0) for k in active_phases
                ]
                colors = [
                    (
                        "#9e9e9e"
                        if not is_finite_number(sr)
                        else (
                            "#4caf50"
                            if sr >= 0.8
                            else "#ff9800" if sr >= 0.5 else "#f44336"
                        )
                    )
                    for sr in success_rates
                ]

                chart_opts = {
                    "tooltip": {"trigger": "axis"},
                    "grid": {"left": "25%", "right": "5%"},
                    "xAxis": {"type": "value", "name": "Duration (s)"},
                    "yAxis": {
                        "type": "category",
                        "data": names,
                        "axisLabel": {"width": 150, "overflow": "truncate"},
                    },
                    "series": [
                        {
                            "type": "bar",
                            "data": [
                                {"value": t, "itemStyle": {"color": c}}
                                for t, c in zip(times, colors)
                            ],
                        }
                    ],
                }
                ui.echart(chart_opts).classes("w-full").style("height: 300px")
            _name_left_out(unreadable_phases)

        # Operation timings table
        if isinstance(timing, dict) and timing:
            ui.label("Operation Timings").classes("text-subtitle2 q-mt-md q-mb-sm")
            durations, unreadable = _split_readable(timing)
            rows = sorted(
                [
                    {"operation": k, "duration": round(v, 4)}
                    for k, v in durations.items()
                ],
                key=lambda r: r["duration"],
                reverse=True,
            )
            rows += [{"operation": k, "duration": UNREADABLE} for k in unreadable]
            columns = [
                {
                    "name": "operation",
                    "label": "Operation",
                    "field": "operation",
                    "sortable": True,
                },
                {
                    "name": "duration",
                    "label": "Duration (s)",
                    "field": "duration",
                    "sortable": True,
                },
            ]
            ui.table(columns=columns, rows=rows, row_key="operation").classes(
                "w-full"
            ).props("dense flat")


def _percent_card(
    title: str,
    usage: dict,
    key: str,
    icon: str,
    color: str,
    high_color: Optional[str] = None,
) -> None:
    """Show one percentage of a resource, or "n/a" in grey when it is unreadable.

    Args:
        title: The card's title.
        usage: The resource's section of the metrics.
        key: The figure's key in ``usage``; a missing one reads 0.0%.
        icon: The card's icon.
        color: The icon's colour.
        high_color: The icon's colour for a figure above 80%, when it has one.
    """
    from panther.core.metrics.data_loader import UNREADABLE, read_metric_number

    value = read_metric_number(usage, key, 0)
    if value == UNREADABLE:
        stat_card(title, UNREADABLE, icon=icon, color="grey")
    else:
        stat_card(
            title,
            f"{value:.1f}%",
            icon=icon,
            color=high_color if high_color and value > 80 else color,
        )


def _chart_series(
    timeseries: List[Dict[str, Any]], metric: str
) -> Tuple[List[Optional[float]], int]:
    """Return one line of the resource chart.

    Args:
        timeseries: What ``MetricsDataLoader.get_timeseries`` gives.
        metric: The metric's name, such as ``cpu_percent``.

    Returns:
        One value per entry, None where the entry has none that is readable,
        and the number of unreadable values.
    """
    from panther.core.metrics.data_loader import UNREADABLE, read_metric_number

    values = [read_metric_number(entry, metric) for entry in timeseries]
    series = [None if v in (None, UNREADABLE) else float(v) for v in values]
    return series, values.count(UNREADABLE)


def _render_resource_section(data: dict) -> None:
    """Resource usage: stat cards + time-series line chart.

    The chart leaves out an unreadable value, and a line below it says at how
    many of its times.
    """
    with error_boundary("Resource Usage"):
        resource = data.get("resource_metrics", {})
        if not isinstance(resource, dict) or not resource:
            ui.label("No resource metrics recorded.").classes("text-grey-6")
            return

        cpu = resource.get("cpu_usage", {})
        mem = resource.get("memory_usage", {})

        # Stat cards
        with ui.row().classes("w-full gap-4 q-mb-md"):
            if isinstance(cpu, dict) and "average" in cpu:
                _percent_card("Avg CPU", cpu, "average", "memory", "blue")
                _percent_card("Peak CPU", cpu, "peak", "trending_up", "blue", "orange")
            if isinstance(mem, dict) and "average" in mem:
                _percent_card("Avg Memory", mem, "average", "storage", "green")
                _percent_card(
                    "Peak Memory", mem, "peak", "trending_up", "green", "orange"
                )

        # Time-series chart from raw metrics
        from panther.core.metrics import MetricsDataLoader

        timeseries = MetricsDataLoader.get_timeseries(data)
        if timeseries:
            ui.label("Resource Usage Over Time").classes(
                "text-subtitle2 q-mt-md q-mb-sm"
            )
            timestamps = [str(t["timestamp"]) for t in timeseries]
            cpu_series, cpu_left_out = _chart_series(timeseries, "cpu_percent")
            mem_series, mem_left_out = _chart_series(timeseries, "memory_percent")

            chart_opts = {
                "tooltip": {"trigger": "axis"},
                "legend": {"data": ["CPU %", "Memory %"]},
                "xAxis": {
                    "type": "category",
                    "data": timestamps,
                    "axisLabel": {"rotate": 45},
                },
                "yAxis": {"type": "value", "name": "%", "max": 100},
                "series": [
                    {
                        "name": "CPU %",
                        "type": "line",
                        "data": cpu_series,
                        "smooth": True,
                        "lineStyle": {"color": "#2196f3"},
                        "itemStyle": {"color": "#2196f3"},
                    },
                    {
                        "name": "Memory %",
                        "type": "line",
                        "data": mem_series,
                        "smooth": True,
                        "lineStyle": {"color": "#4caf50"},
                        "itemStyle": {"color": "#4caf50"},
                    },
                ],
            }
            if len(timestamps) > 30:
                chart_opts["dataZoom"] = [
                    {
                        "type": "slider",
                        "xAxisIndex": 0,
                        "start": 0,
                        "end": int(30 / len(timestamps) * 100),
                    },
                    {"type": "inside", "xAxisIndex": 0},
                ]
            ui.echart(chart_opts).classes("w-full").style("height: 350px")
            _name_left_out(
                f"{line} at {count} of {len(timeseries)} times"
                for line, count in (("CPU %", cpu_left_out), ("Memory %", mem_left_out))
                if count
            )


def _render_insights_section(data: dict) -> None:
    """Error analysis + performance insights.

    The error chart leaves out a category whose count is unreadable and names it
    below. The error timeline leaves out an entry that is not a mapping.
    """
    with error_boundary("Performance Insights"):
        from panther.core.metrics import MetricsDataLoader
        from panther.core.metrics.data_loader import (
            UNREADABLE,
            read_metric_number,
            read_section,
        )

        insights = MetricsDataLoader.get_performance_insights(data)
        error_metrics = read_section(data, "error_metrics")

        # Stat cards
        score = insights.get("performance_score", "unknown")
        score_color = {
            "excellent": "green",
            "good": "blue",
            "fair": "orange",
            "poor": "red",
        }.get(score, "grey")
        score_icon = {
            "excellent": "emoji_events",
            "good": "thumb_up",
            "fair": "warning",
            "poor": "error",
        }.get(score, "help")

        total_errors = read_metric_number(error_metrics, "total_errors", 0)
        if total_errors == UNREADABLE:
            errors_color = "grey"
        else:
            errors_color = "red" if total_errors > 0 else "green"

        with ui.row().classes("w-full gap-4 q-mb-md"):
            stat_card(
                "Performance",
                score.capitalize(),
                icon=score_icon,
                color=score_color,
            )
            stat_card(
                "Total Errors",
                str(total_errors),
                icon="bug_report",
                color=errors_color,
            )

        # Alerts
        alerts = insights.get("alerts", [])
        if alerts:
            ui.label("Alerts").classes("text-subtitle2 q-mt-md q-mb-sm")
            for alert in alerts:
                color_cls = (
                    "text-red-9 bg-red-1"
                    if "Critical" in alert
                    else "text-orange-9 bg-orange-1"
                )
                with ui.card().classes(f"w-full q-pa-sm q-mb-xs {color_cls}"):
                    ui.label(alert).classes("text-caption")

        # Bottlenecks
        bottlenecks = insights.get("bottlenecks", [])
        if bottlenecks:
            ui.label("Bottlenecks").classes("text-subtitle2 q-mt-md q-mb-sm")
            rows = [
                {
                    "operation": b["operation"],
                    "avg_time": round(float(b["average_time"]), 2),
                    "total_time": round(float(b["total_time"]), 2),
                }
                for b in bottlenecks
            ]
            columns = [
                {
                    "name": "operation",
                    "label": "Operation",
                    "field": "operation",
                    "sortable": True,
                },
                {
                    "name": "avg_time",
                    "label": "Avg Time (s)",
                    "field": "avg_time",
                    "sortable": True,
                },
                {
                    "name": "total_time",
                    "label": "Total Time (s)",
                    "field": "total_time",
                    "sortable": True,
                },
            ]
            ui.table(columns=columns, rows=rows, row_key="operation").classes(
                "w-full"
            ).props("dense flat")

        # Recommendations
        recommendations = insights.get("recommendations", [])
        if recommendations:
            ui.label("Recommendations").classes("text-subtitle2 q-mt-md q-mb-sm")
            for rec in recommendations:
                with ui.row().classes("items-center gap-2"):
                    ui.icon("lightbulb", size="sm").classes("text-amber")
                    ui.label(rec).classes("text-caption")

        # Error category pie chart
        if error_metrics:
            counts, unreadable = _split_readable(
                read_section(error_metrics, "error_categories") or {}
            )
            if counts or unreadable:
                ui.label("Error Distribution").classes("text-subtitle2 q-mt-md q-mb-sm")
            if counts:
                pie_data = [{"name": cat, "value": n} for cat, n in counts.items()]
                chart_opts = {
                    "tooltip": {"trigger": "item"},
                    "series": [
                        {
                            "type": "pie",
                            "radius": ["40%", "70%"],
                            "data": pie_data,
                            "emphasis": {
                                "itemStyle": {
                                    "shadowBlur": 10,
                                    "shadowOffsetX": 0,
                                    "shadowColor": "rgba(0, 0, 0, 0.5)",
                                }
                            },
                        }
                    ],
                }
                ui.echart(chart_opts).classes("w-full").style("height: 300px")
            _name_left_out(unreadable)

            # Error timeline table
            timeline = error_metrics.get("error_timeline", [])
            if isinstance(timeline, list):
                timeline = [e for e in timeline if isinstance(e, dict)]
            else:
                timeline = []
            if timeline:
                ui.label("Error Timeline").classes("text-subtitle2 q-mt-md q-mb-sm")
                rows = [
                    {
                        "phase": e.get("phase", ""),
                        "component": e.get("component", ""),
                        "error_type": e.get("error_type", ""),
                        "message": e.get("error_message", ""),
                    }
                    for e in timeline[:50]  # Limit to 50 entries
                ]
                columns = [
                    {
                        "name": "phase",
                        "label": "Phase",
                        "field": "phase",
                        "sortable": True,
                    },
                    {
                        "name": "component",
                        "label": "Component",
                        "field": "component",
                        "sortable": True,
                    },
                    {
                        "name": "error_type",
                        "label": "Type",
                        "field": "error_type",
                        "sortable": True,
                    },
                    {"name": "message", "label": "Message", "field": "message"},
                ]
                ui.table(columns=columns, rows=rows, row_key="message").classes(
                    "w-full"
                ).props("dense flat")

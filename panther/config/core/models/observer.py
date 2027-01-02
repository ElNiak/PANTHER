"""Observer configuration models."""

import re
from collections.abc import Collection, Iterator, Mapping
from enum import Enum
from typing import Any, List, Optional, Union

from pydantic import Field, ValidationInfo, field_validator

from ..base import BaseConfig
from ..components.field_coercion import refuse_boolean
from ..validators import create_enum_validator

_SIZE_UNITS = {"": 1, "B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}
_SIZE_PATTERN = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMG]?B)?\s*$", re.IGNORECASE)


def parse_file_size(size: Union[int, str]) -> int:
    """Return a file size in bytes from a number of bytes or a "10MB"-style string.

    An explicit zero (``0``, ``"0"`` or ``"0KB"``) is 0 bytes.

    Args:
        size: An integer number of bytes, or text holding a number optionally
            followed by B, KB, MB or GB (1 KB = 1024 bytes).

    Returns:
        The size in bytes.

    Raises:
        ValueError: If the size is not of that form (a float such as 1024.0 is
            not), is a non-zero number that comes to less than one byte (such
            as "0.5" or "0.4B"), or is too large to count in bytes.
    """
    if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
        return size
    match = _SIZE_PATTERN.match(size) if isinstance(size, str) else None
    if match is None:
        raise ValueError(
            f"max_file_size must be a whole number of bytes (an integer) or a "
            f"size such as 10MB (a number followed by B, KB, MB or GB), "
            f"got {size!r}"
        )
    number, unit = match.groups()
    try:
        size_in_bytes = int(float(number) * _SIZE_UNITS[(unit or "").upper()])
    except OverflowError as error:
        raise ValueError(
            f"max_file_size is too large to count in bytes, got {size!r}"
        ) from error
    if size_in_bytes == 0 and float(number) != 0:
        raise ValueError(
            f"max_file_size must be 0 (no rotation) or at least one byte, "
            f"got {size!r}"
        )
    return size_in_bytes


class StorageFormat(str, Enum):
    """Format of the test results file the storage observer writes."""

    JSON = "json"
    CSV = "csv"


class ReportFormat(str, Enum):
    """Experiment report format (the JSON summary is always written)."""

    MARKDOWN = "markdown"
    JSON = "json"


class EventImportanceThreshold(str, Enum):
    """Lowest event importance a logger observer writes a line for.

    Attributes:
        LOW: Every event, routine ones included (a Docker build start, step
            progress, a step started).
        MEDIUM: Notable events (a service started, an environment ready) and
            above, with every event type the summarizer does not classify.
        HIGH: Important events (a test completed, a service error) and above,
            and every line logged at ERROR (a failed Docker build).
        CRITICAL: Must-see events only (a test or an experiment failed), and
            every line logged at ERROR (a failed Docker build, a service or
            environment error).
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class BaseObserverConfig(BaseConfig):
    """Base configuration for all observers."""

    enabled: bool = Field(True, description="Whether this observer is enabled")
    priority: int = Field(
        100,
        ge=0,
        le=1000,
        description="Observer priority (lower executes first)",
        examples=[0, 50, 100, 200],
    )
    auto_register: bool = Field(
        False, description="Whether to automatically register with event manager"
    )

    @field_validator("priority", mode="before")
    @classmethod
    def refuse_boolean_priority(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false as priority, before it could be read as 1 or 0.

        Args:
            value: The configured priority, as given.
            info: The field being validated.

        Returns:
            The priority, unchanged.

        Raises:
            ValueError: If the priority is a boolean.
        """
        return refuse_boolean(value, str(info.field_name))


class LoggerObserverConfig(BaseObserverConfig):
    """Logger observer configuration."""

    log_level: str = Field("INFO", description="Log level for this observer")
    enable_colors: bool = Field(
        True,
        description="Has no effect on this observer's lines: its console follows "
        "logging.enable_colors, and its log files are plain text",
    )
    correlation_tracking: bool = Field(
        False, description="Enable correlation ID tracking"
    )
    log_to_file: bool = Field(True, description="Log to file")
    log_to_console: bool = Field(True, description="Log to console")
    file_rotation: bool = Field(True, description="Enable log file rotation")
    max_file_size: Union[int, str] = Field(
        "10MB",
        description=(
            "Size at which the event log file rotates: an integer number of "
            "bytes, or text holding a number optionally followed by B, KB, MB "
            "or GB (1 KB = 1024 bytes). 0 means the file never rotates; a "
            "non-zero size under one byte is refused"
        ),
    )
    backup_count: int = Field(
        5, ge=0, le=100, description="Number of backup files to keep"
    )
    include_data: bool = Field(True, description="Include data in log events")
    include_event_id: bool = Field(True, description="Include event ID in log messages")
    include_timestamp: bool = Field(
        False, description="Include timestamp in log messages"
    )
    output_file: Optional[str] = Field(None, description="Output file for logger")
    structured_output: bool = Field(
        False, description="Enable structured output format"
    )
    max_data_length: int = Field(
        1000,
        ge=1,
        description=(
            "Longest details text and data dump in a plain-text log line, in "
            "characters, the '...' that marks a cut included; structured output "
            "carries the details whole"
        ),
    )
    importance_threshold: EventImportanceThreshold = Field(
        EventImportanceThreshold.MEDIUM,
        description=(
            "Lowest event importance that writes a line (low, medium, high or "
            "critical). low adds routine events: a Docker build start, written "
            "at INFO, and step progress and step starts, written at DEBUG, so "
            "they show in a DEBUG run, or at INFO with structured_output. high "
            "keeps only important events (a test or an experiment completed, a "
            "step, service or environment error) and failures (a test or an "
            "experiment failed), and leaves out notable ones (service started, "
            "environment ready) and every event type the summarizer does not "
            "classify, which counts as medium. critical keeps only a test's or "
            "an experiment's failure. At high and critical a line logged at "
            "ERROR is still written (a failed Docker build, a service or "
            "environment error), but any failure the summarizer's table does "
            "not list is logged at INFO and left out, for example a tester's "
            "failed analysis, an experiment's plugin-loading failure, a test's "
            "setup, environment setup, deployment or execution failure, a "
            "service's preparation or deployment failure, an environment's "
            "initialization, setup, deployment or teardown failure, or an "
            "assertion error"
        ),
        examples=["low", "medium", "high", "critical"],
    )

    @field_validator("importance_threshold", mode="before")
    @classmethod
    def validate_importance_threshold(cls, value: Any) -> Any:
        """Convert the configured threshold to an EventImportanceThreshold.

        Args:
            value: The configured threshold, as given; text in any case.

        Returns:
            The threshold as an EventImportanceThreshold, or the value
            unchanged when it is not text.

        Raises:
            ValueError: If the text names no importance.
        """
        return create_enum_validator(EventImportanceThreshold)(cls, value)

    @field_validator("backup_count", "max_data_length", mode="before")
    @classmethod
    def refuse_boolean_numbers(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false as a count or a length, before it is read as 1 or 0.

        Args:
            value: The configured number, as given.
            info: The field being validated.

        Returns:
            The number, unchanged.

        Raises:
            ValueError: If the number is a boolean.
        """
        return refuse_boolean(value, str(info.field_name))

    @field_validator("max_file_size", mode="before")
    @classmethod
    def validate_max_file_size(cls, value: Any) -> Union[int, str]:
        """Refuse a max_file_size that is not a size, before a bool could pass as 1.

        Args:
            value: The configured size, as given.

        Returns:
            The size, unchanged.

        Raises:
            ValueError: If the size is not an integer number of bytes or text
                holding a number optionally followed by B, KB, MB or GB, or
                is a non-zero number that comes to less than one byte.
        """
        parse_file_size(value)
        return value


class MetricsObserverConfig(BaseObserverConfig):
    """Metrics observer configuration."""

    log_level: str = Field("INFO", description="Log level for this observer")
    collect_system_metrics: bool = Field(True, description="Collect system metrics")
    publish_interval: int = Field(
        30,
        ge=1,
        le=3600,
        description="Metrics publish interval (seconds)",
        json_schema_extra={"unit": "seconds"},
    )
    export_path: Optional[str] = Field(None, description="Path to export metrics")
    include_histograms: bool = Field(True, description="Include histogram data")
    include_percentiles: bool = Field(True, description="Include percentile data")
    percentiles: List[Union[int, float]] = Field(
        [50, 90, 95, 99], description="Percentiles to calculate, each from 0 to 100"
    )
    publish_metrics: bool = Field(True, description="Enable metrics publishing")
    enable_real_time_monitoring: bool = Field(
        True, description="Enable real-time metrics monitoring"
    )
    resource_collection_interval: int = Field(
        5,
        ge=1,
        le=3600,
        description="Resource collection interval (seconds)",
        json_schema_extra={"unit": "seconds"},
    )
    metric_collection_interval: int = Field(
        10,
        ge=1,
        le=3600,
        description="Metric collection interval (seconds)",
        json_schema_extra={"unit": "seconds"},
    )

    @field_validator(
        "publish_interval",
        "resource_collection_interval",
        "metric_collection_interval",
        mode="before",
    )
    @classmethod
    def refuse_boolean_numbers(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false as an interval, before it is read as 1 or 0 seconds.

        Args:
            value: The configured interval, as given.
            info: The field being validated.

        Returns:
            The interval, unchanged.

        Raises:
            ValueError: If the interval is a boolean.
        """
        return refuse_boolean(value, str(info.field_name))

    @field_validator("percentiles", mode="before")
    @classmethod
    def refuse_boolean_percentiles(cls, value: Any) -> Any:
        """Refuse true or false as a percentile, before it could be read as 1 or 0.

        Any collection of percentiles the list field accepts is checked: a list,
        a tuple, a set, a frozenset or a deque, and an iterator such as a
        generator, which is read into a list first so the check does not use it
        up.

        Args:
            value: The configured percentiles, as given.

        Returns:
            The percentiles, unchanged, or as a list when given as an iterator.

        Raises:
            ValueError: If a percentile is a boolean.
        """
        if isinstance(value, Iterator):
            value = list(value)
        if isinstance(value, Collection) and not isinstance(
            value, (str, bytes, Mapping)
        ):
            for percentile in value:
                if isinstance(percentile, bool):
                    raise ValueError(
                        f"each percentile must be a number, got {percentile}"
                    )
        return value

    @field_validator("percentiles")
    @classmethod
    def validate_percentiles(
        cls, value: List[Union[int, float]]
    ) -> List[Union[int, float]]:
        """Refuse a percentile outside 0 to 100.

        Args:
            value: The configured percentiles.

        Returns:
            The percentiles, unchanged.

        Raises:
            ValueError: If a percentile is below 0 or above 100.
        """
        for percentile in value:
            if not 0 <= percentile <= 100:
                raise ValueError(
                    f"each percentile must be from 0 to 100, got {percentile}"
                )
        return value


class StorageObserverConfig(BaseObserverConfig):
    """Storage observer configuration."""

    log_level: str = Field("INFO", description="Log level for this observer")
    storage_path: str = Field("outputs/storage", description="Storage path")
    enable_compression: bool = Field(
        False,
        description="Write each data backup as a .tar.gz archive instead of a folder",
    )
    storage_format: StorageFormat = Field(
        StorageFormat.JSON,
        description="Format of the test_results_<timestamp> file written at flush",
        examples=["json", "csv"],
    )
    buffer_size: int = Field(
        1000,
        ge=1,
        le=100000,
        description="Most stored events held in memory before they are written to "
        "their files",
    )
    flush_interval: int = Field(
        60,
        ge=1,
        le=86400,
        description="Most seconds pending events wait before the next event writes "
        "them to events.jsonl",
        json_schema_extra={"unit": "seconds"},
    )
    auto_backup: bool = Field(True, description="Whether to automatically backup data")
    backup_interval: int = Field(
        3600,
        ge=60,
        le=604800,
        description="Backup interval in seconds (default 1 hour)",
        json_schema_extra={"unit": "seconds"},
    )
    max_storage_size: Optional[int] = Field(
        None,
        ge=0,
        description=(
            "Bytes the storage observer's own event files (.jsonl) may reach; other"
            " files in the output folder are not counted (0 or unset: no limit)"
        ),
    )
    batch_size: int = Field(
        100,
        ge=1,
        le=10000,
        description="Number of events to batch before writing",
    )

    @field_validator(
        "buffer_size",
        "flush_interval",
        "backup_interval",
        "max_storage_size",
        "batch_size",
        mode="before",
    )
    @classmethod
    def refuse_boolean_numbers(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false as a storage number, before it is read as 1 or 0.

        Args:
            value: The configured number, as given.
            info: The field being validated.

        Returns:
            The number, unchanged.

        Raises:
            ValueError: If the number is a boolean.
        """
        return refuse_boolean(value, str(info.field_name))

    @field_validator("storage_format", mode="before")
    @classmethod
    def validate_storage_format(cls, v):
        """Convert string to StorageFormat enum."""
        return create_enum_validator(StorageFormat)(cls, v)


class ExperimentObserverConfig(BaseObserverConfig):
    """Experiment observer configuration."""

    log_level: str = Field("INFO", description="Log level for this observer")
    track_timing: bool = Field(True, description="Track timing information")
    track_steps: bool = Field(True, description="Track experiment steps")
    generate_report: bool = Field(True, description="Generate experiment report")
    report_format: ReportFormat = Field(
        ReportFormat.MARKDOWN,
        description=(
            "markdown writes EXPERIMENT_REPORT.md beside experiment_summary.json; "
            "json writes experiment_summary.json alone. With generate_report "
            "false no EXPERIMENT_REPORT.md is written, whatever the format"
        ),
        examples=["markdown", "json"],
    )

    @field_validator("report_format", mode="before")
    @classmethod
    def validate_report_format(cls, v):
        """Convert string to ReportFormat enum."""
        return create_enum_validator(ReportFormat)(cls, v)

    include_graphs: bool = Field(True, description="Include graphs in report")
    detailed_errors: bool = Field(
        True, description="Include detailed error information"
    )
    output_dir: Optional[str] = Field(
        None, description="Output directory for experiment results"
    )
    test_name: Optional[str] = Field(
        None, description="Name of the test being observed"
    )


class CommandAuditObserverConfig(BaseConfig):
    """Command audit observer configuration."""

    enabled: bool = Field(
        False,
        description=(
            "Record, in the experiment's command_audit.json, the commands each "
            "Docker Compose service's entrypoint receives per phase and test, the "
            "execution environments' changes to them per service, and each "
            "configuration file rendered (off by default; the file holds the "
            "commands in clear text, and at the DEBUG log level so does the "
            "experiment's event_debug_export.json)"
        ),
    )


class ObserversConfig(BaseConfig):
    """Container for all observer configurations."""

    logger: Optional[LoggerObserverConfig] = Field(
        default_factory=LoggerObserverConfig,
        description="Logger observer configuration",
    )
    metrics: Optional[MetricsObserverConfig] = Field(
        default_factory=MetricsObserverConfig,
        description="Metrics observer configuration",
    )
    storage: Optional[StorageObserverConfig] = Field(
        default_factory=StorageObserverConfig,
        description="Storage observer configuration",
    )
    experiment: Optional[ExperimentObserverConfig] = Field(
        default_factory=ExperimentObserverConfig,
        description="Experiment observer configuration",
    )
    command_audit: Optional[CommandAuditObserverConfig] = Field(
        default_factory=CommandAuditObserverConfig,
        description="Command audit observer configuration",
    )

    def get_enabled_observers(self) -> dict:
        """Get only enabled observers.

        Returns:
            Dictionary of enabled observer configurations
        """
        enabled = {}

        for name in ["logger", "metrics", "storage", "experiment", "command_audit"]:
            observer = getattr(self, name, None)
            if observer and observer.enabled:
                enabled[name] = observer

        return enabled

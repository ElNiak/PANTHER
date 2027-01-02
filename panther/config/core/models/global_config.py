"""Global configuration models."""

import logging
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Union

from pydantic import Field, field_validator

from ..base import BaseConfig
from ..utils.sensitive_keys import sensitive_placeholder
from ..validators import create_enum_validator, logging_level_validator
from .observer import ObserversConfig

if TYPE_CHECKING:
    from panther.core.metrics import MetricsCollector


class LoggingLevel(str, Enum):
    """Logging level enumeration.

    TRACE is LoggerFactory's level 5, below DEBUG.
    """

    TRACE = "TRACE"
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class DockerNetworkMode(str, Enum):
    """Docker network mode."""

    BRIDGE = "bridge"
    HOST = "host"
    NONE = "none"
    OVERLAY = "overlay"


class ExportFormat(str, Enum):
    """Metrics/data export format."""

    JSON = "json"
    CSV = "csv"
    PROMETHEUS = "prometheus"


class FeatureLogLevelsConfig(BaseConfig):
    """Feature-specific log level configuration.

    Each key is a feature of the logging feature registry
    (``panther.core.utils.feature_registry``), in the registry's order. A key
    that is not one of these fields loads but sets no level, whatever its
    value, and the global configuration check warns about it.
    """

    command_generation: Optional[LoggingLevel] = Field(
        None, description="Command generation"
    )
    template_rendering: Optional[LoggingLevel] = Field(
        None, description="Template rendering"
    )
    port_management: Optional[LoggingLevel] = Field(None, description="Port management")
    docker_compose: Optional[LoggingLevel] = Field(
        None, description="Docker Compose environments"
    )
    localhost_container: Optional[LoggingLevel] = Field(
        None, description="Single-container localhost environments"
    )
    docker_operations: Optional[LoggingLevel] = Field(
        None, description="Docker builds and containers"
    )
    config_processing: Optional[LoggingLevel] = Field(
        None, description="Configuration processing"
    )
    data_storage: Optional[LoggingLevel] = Field(None, description="Data storage")
    event_system: Optional[LoggingLevel] = Field(
        None, description="Events, state and observers"
    )
    output_aggregation: Optional[LoggingLevel] = Field(
        None, description="Output aggregation"
    )
    file_operations: Optional[LoggingLevel] = Field(
        None, description="File, output and utility operations"
    )
    ivy_operations: Optional[LoggingLevel] = Field(None, description="Ivy operations")
    service_managers: Optional[LoggingLevel] = Field(
        None, description="Service manager operations"
    )
    quic_services: Optional[LoggingLevel] = Field(
        None, description="QUIC implementations"
    )
    shadow_ns: Optional[LoggingLevel] = Field(
        None, description="Shadow network simulator environments"
    )
    execution_environment: Optional[LoggingLevel] = Field(
        None, description="Execution environments"
    )
    network_environments: Optional[LoggingLevel] = Field(
        None, description="Network environments"
    )
    protocol_communication: Optional[LoggingLevel] = Field(
        None, description="Protocol communication"
    )
    plugin_loading: Optional[LoggingLevel] = Field(None, description="Plugin loading")
    certificate_management: Optional[LoggingLevel] = Field(
        None, description="Certificates and TLS"
    )
    network_setup: Optional[LoggingLevel] = Field(None, description="Network setup")
    metrics_collection: Optional[LoggingLevel] = Field(
        None, description="Metrics collection"
    )
    result_processing: Optional[LoggingLevel] = Field(
        None, description="Result processing"
    )
    test_execution: Optional[LoggingLevel] = Field(None, description="Test execution")
    validation_checks: Optional[LoggingLevel] = Field(
        None, description="Validation checks"
    )
    error_handling: Optional[LoggingLevel] = Field(None, description="Error handling")
    experiment_workflow: Optional[LoggingLevel] = Field(
        None, description="Experiment workflow tracking"
    )

    @field_validator("*", mode="before")
    @classmethod
    def validate_log_level(cls, v):
        """Validate and convert log level values to LoggingLevel enum."""
        if v is not None and isinstance(v, str):
            try:
                return LoggingLevel(v.upper())
            except ValueError:
                valid = [e.value for e in LoggingLevel]
                raise ValueError(f"Invalid log level: '{v}'. Valid values are: {valid}")
        return v

    def to_dict(self, **kwargs) -> Dict[str, Any]:
        """Convert to dictionary, excluding None values."""
        data = super().to_dict(**kwargs)
        # Filter out None values for cleaner output
        return {k: v for k, v in data.items() if v is not None}


class LoggingConfig(BaseConfig):
    """Logging configuration."""

    level: LoggingLevel = Field(LoggingLevel.INFO, description="Global log level")
    format: str = Field(
        "%(asctime)s [%(levelname)s] - %(module)s - %(message)s",
        description="Log format string",
    )
    enable_colors: bool = Field(
        True,
        description="Color the console's log lines on a terminal; the log files "
        "are plain text",
    )
    debug_file_logging: bool = Field(
        True,
        description="Enable debug-level logging to files while respecting configured level for console",
    )
    feature_levels: Optional[FeatureLogLevelsConfig] = Field(
        default_factory=FeatureLogLevelsConfig,
        description="Feature-specific log levels; null sets none, as an omitted "
        "key does",
    )

    @field_validator("level", mode="before")
    @classmethod
    def validate_level(cls, v):
        """Convert string to LoggingLevel enum."""
        return logging_level_validator(cls, v)

    @field_validator("feature_levels", mode="before")
    @classmethod
    def load_a_null_feature_levels_as_empty(cls, v: Any) -> Any:
        """Read a null ``feature_levels`` as an empty one.

        A null and an omitted ``feature_levels`` then load alike, so either
        clears the levels an earlier experiment in the same process set.

        Args:
            v: The ``feature_levels`` value as given.

        Returns:
            An empty mapping for None, else ``v`` unchanged.
        """
        return {} if v is None else v


class PathsConfig(BaseConfig):
    """Paths configuration."""

    output_dir: str = Field("outputs", description="Output directory")
    log_dir: str = Field("outputs/logs", description="Log directory")
    plugin_dir: str = Field("panther/plugins", description="Plugin directory")
    cert_dir: Optional[str] = Field(None, description="Certificate directory")


class DockerUserMappingConfig(BaseConfig):
    """Docker user mapping configuration, which no test uses."""

    run_as_host_user: bool = Field(
        False, description="Name the host user. No test uses it"
    )
    custom_uid: Optional[int] = Field(
        None,
        ge=0,
        le=65534,
        description="Custom user ID. No test uses it",
        examples=[1000, 0],
        json_schema_extra={"category": "docker"},
    )
    custom_gid: Optional[int] = Field(
        None,
        ge=0,
        le=65534,
        description="Custom group ID. No test uses it",
        examples=[1000, 0],
        json_schema_extra={"category": "docker"},
    )
    fallback_to_root: bool = Field(
        True,
        description="Name root when the host has no user IDs, instead of ending the "
        "test with an error. No test uses the user it names",
    )


class ServiceDockerOverrideConfig(BaseConfig):
    """Per-service Docker build overrides. None = inherit from global DockerConfig."""

    force_build_docker_image: Optional[bool] = Field(
        None, description="Override global force_build for this service"
    )
    no_docker_cache: Optional[bool] = Field(
        None, description="Override global no_docker_cache for this service"
    )
    use_buildx: Optional[bool] = Field(
        None, description="Override global use_buildx for this service"
    )
    target_platform: Optional[str] = Field(
        None, description="Override global target_platform for this service"
    )
    build_args: Optional[Dict[str, str]] = Field(
        None,
        description="Build arguments of this service's image, merged over the "
        "global build_args. Those its build file takes give the image a name of its "
        "own, so two services of one program can differ in them",
    )


class DockerConfig(BaseConfig):
    """Docker configuration."""

    force_build_docker_image: bool = Field(
        True,
        description="Build again what Docker already has, each image once in an "
        "experiment: the services' images, their base image and the Shadow "
        "simulator's; false builds only the missing ones, and the image that a "
        "Localhost or Shadow test starts, which every test builds",
    )
    log_docker_image_build: bool = Field(
        True, description="Log Docker image build process"
    )
    user_mapping: DockerUserMappingConfig = Field(
        default_factory=DockerUserMappingConfig,
        description="User the containers would run as. A test whose setting names "
        "another user logs a WARNING. Docker Compose tests do not use it: each "
        "service's container runs as its image's own user. Localhost and Shadow "
        "tests do not use it: their container runs as root",
    )
    registry: Optional[str] = Field(None, description="Docker registry URL")
    build_args: Dict[str, str] = Field(
        default_factory=dict,
        description="Build arguments of every service's image, a name and a value "
        "each. The image's name gets a short code of those that its build file "
        "declares with ARG, so another value gives another image; the values "
        "themselves are not in it. What PANTHER sets itself, such as VERSION, "
        "stays, and the base images take none",
    )
    cache_from: Optional[str] = Field(
        None,
        description="Cache source for image builds: buildx receives it as "
        "--cache-from <value> (an image reference or a cache spec such as "
        "type=registry,ref=<image>); the plain Docker build receives it as "
        "cache_from=[<value>] and takes image references only",
    )
    network_mode: DockerNetworkMode = Field(
        DockerNetworkMode.BRIDGE,
        description="Docker network mode",
        examples=["bridge", "host", "none"],
        json_schema_extra={"category": "docker"},
    )

    @field_validator("network_mode", mode="before")
    @classmethod
    def validate_network_mode(cls, v):
        """Convert string to DockerNetworkMode enum."""
        return create_enum_validator(DockerNetworkMode)(cls, v)

    docker_host_override: Optional[str] = Field(
        None,
        description="Docker server this run uses, such as "
        "unix:///path/to/docker.sock. Taken as written; blank or null names "
        "none. It wins over DOCKER_HOST and over the context chosen with 'docker "
        "context use'; a run without it uses those. DOCKER_TLS_VERIFY and "
        "DOCKER_CERT_PATH still apply. Meant for another Docker on this machine, "
        "because containers mount local folders. A buildx_builder named here "
        "keeps its own server. A DOCKER_HOST in a service's environment reaches "
        "that service only and does not change the server docker compose uses",
        examples=["unix:///path/to/docker.sock"],
    )

    # Docker Buildx configuration fields
    use_buildx: bool = Field(
        True, description="Enable Docker Buildx for cross-platform builds"
    )
    target_platform: Optional[str] = Field(
        None,
        description="Override target platform (e.g., linux/amd64, linux/arm64). If None, auto-detects based on host architecture",
    )
    buildx_builder: str = Field("default", description="Buildx builder instance name")
    multi_platform: bool = Field(
        False, description="Enable multi-platform image building"
    )
    no_docker_cache: bool = Field(
        False,
        description="Skip Docker build layer cache entirely (passes --no-cache to builds). "
        "Does not imply force_build_docker_image: a service's image that is there under "
        "the target platform's name is still used, unless force_build_docker_image "
        "is set too, as the --no-docker-cache option does. "
        "The tests and replays of one experiment share an image once it is built. "
        "Where builds are forced, the next experiment of the web app builds every "
        "image without the cache again: about half an hour for the Ivy tester's",
    )

    # End-of-experiment Docker cleanup steps
    remove_images_after: bool = Field(
        True,
        description="Remove the dangling images PANTHER built when the experiment "
        "ends; false keeps them from this end-of-experiment prune only (the Shadow "
        "network environment still removes them after each build of the simulator's "
        "image)",
    )
    remove_containers_after: bool = Field(
        True,
        description="Remove the exited PANTHER containers when the experiment ends, "
        "except those of a test that is live or stopped within the last hour, which a "
        "later run removes; "
        "false keeps them all from this end-of-experiment prune only (each "
        "docker_compose test's teardown still runs compose down -v, which removes "
        "its project's containers)",
    )
    remove_docker_volume: bool = Field(
        True,
        description="Remove the orphaned PANTHER volumes when the experiment ends, "
        "except those of a test that is live, or that stopped or made them within the "
        "last hour, which a later run removes; "
        "false keeps them all from this end-of-experiment prune only (each "
        "docker_compose test's teardown still runs compose down -v, which removes "
        "its project's volumes)",
    )


_resolve_logger = logging.getLogger(__name__)


def resolve_docker_build_config(
    global_docker: DockerConfig,
    service_docker: Optional[ServiceDockerOverrideConfig] = None,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """Resolve per-service Docker overrides over global defaults.

    Returns a flat dict with resolved values for use in build_image().
    For build_args: service values are merged OVER global values (service wins on key collision).
    For all other fields: service value used if not None, else global value.
    The DEBUG line of a service build argument that overrides a global one
    shows a sensitive argument's two values as its placeholder
    (``panther.config.core.utils.sensitive_keys``).
    """
    _log = logger or _resolve_logger
    resolved = {
        "force_build_docker_image": global_docker.force_build_docker_image,
        "no_docker_cache": global_docker.no_docker_cache,
        "use_buildx": global_docker.use_buildx,
        "target_platform": global_docker.target_platform,
        "build_args": dict(global_docker.build_args),
    }

    if service_docker is None:
        return resolved

    for field in (
        "force_build_docker_image",
        "no_docker_cache",
        "use_buildx",
        "target_platform",
    ):
        val = getattr(service_docker, field)
        if val is not None:
            old_val = resolved[field]
            if old_val != val:
                _log.debug("Service override: %s = %s (was %s)", field, val, old_val)
            resolved[field] = val

    if service_docker.build_args is not None:
        overridden = set(service_docker.build_args) & set(resolved["build_args"])
        for key in overridden:
            placeholder = sensitive_placeholder(key)
            _log.debug(
                "Service build_args override: %s = %s (was %s)",
                key,
                placeholder or service_docker.build_args[key],
                placeholder or resolved["build_args"][key],
            )
        resolved["build_args"].update(service_docker.build_args)

    return resolved


class ProgressConfig(BaseConfig):
    """Progress display configuration."""

    enable_progress_bar: bool = Field(True, description="Enable progress bars")
    redirect_logging: bool = Field(True, description="Redirect logs to files")
    show_test_status: bool = Field(True, description="Show test status information")
    use_emojis: bool = Field(True, description="Use emojis in progress display")
    show_docker_events: bool = Field(
        True,
        description="Write the event logger's line (on the console, in event_log.log, "
        "and in event_debug.log in debug mode) for each successful Docker build "
        "and, when observers.logger.importance_threshold is low, for each build "
        "start; false drops both from all three. The Docker builder's own success "
        "line and a failed build's line are always logged",
    )
    update_interval: float = Field(
        0.1,
        ge=0.01,
        le=10.0,
        description=(
            "Shortest gap, in seconds, between two progress lines of one step; "
            "the completion line is never held back"
        ),
        examples=[0.1, 0.5, 1.0],
        json_schema_extra={"unit": "seconds"},
    )


class FastFailConfig(BaseConfig):
    """Fast-fail configuration."""

    enabled: bool = Field(True, description="Enable fast-fail system")
    test_level: bool = Field(False, description="Enable per-test configuration")
    docker_build_failures: bool = Field(True, description="Fail on Docker build errors")
    service_start_failures: bool = Field(
        True, description="Fail on service start errors"
    )
    ivy_compilation_failures: bool = Field(
        True, description="Fail on Ivy compilation errors"
    )
    timeout_cascade_threshold: int = Field(
        1,
        ge=1,
        le=100,
        description="Consecutive timeouts before failing",
        examples=[1, 3, 5],
    )
    critical_only: bool = Field(False, description="Only fail on critical errors")

    # Error categories: declared, and not yet read by any fast-fail check
    docker_runtime_failures: bool = Field(
        True,
        description="Docker container runtime errors category; no fast-fail check "
        "reads it yet",
    )
    resource_exhaustion: bool = Field(
        True,
        description="Resource exhaustion errors category; no fast-fail check reads "
        "it yet",
    )
    network_setup_failures: bool = Field(
        True,
        description="Network setup errors category; no fast-fail check reads it yet",
    )
    configuration_failures: bool = Field(
        True,
        description="Configuration errors category; no fast-fail check reads it yet",
    )
    port_conflict_failures: bool = Field(
        True,
        description="Port conflict errors category; no fast-fail check reads it yet",
    )
    certificate_failures: bool = Field(
        True,
        description="Certificate errors category; no fast-fail check reads it yet",
    )
    plugin_load_failures: bool = Field(
        True,
        description="Plugin load errors category; no fast-fail check reads it yet",
    )
    max_errors_before_fail: Optional[int] = Field(
        None,
        ge=1,
        description="Errors before the experiment fails; no fast-fail check reads "
        "it yet (None: no cap)",
    )

    timeout_cascades: bool = Field(
        True,
        description="Run the timeout cascade check (nothing calls the check yet); "
        "false skips it",
    )
    disk_space_threshold_gb: float = Field(
        0.5,
        ge=0,
        description="Free disk space, in GB, below which a storage observer's check "
        "(on its first event, then at most every 30 seconds) logs an error and, with "
        "fast-fail on (under test_level, for the test that ran), the run ends as "
        "failed after the current test when tests are left; free space from this "
        "value up to the larger of 1 GB and twice it is logged as a warning",
    )


class MetricsConfig(BaseConfig):
    """The experiment-wide metrics collector's configuration.

    When enabled, a run, from the CLI or from the web interface, starts one
    MetricsCollector for the experiment; its export lands in the experiment
    directory's metrics folder. On the CLI, a --enable-metrics,
    --disable-metrics or --metrics-interval flag given on the command line
    wins over this section. The export always writes metrics.json;
    export_format csv adds the CSV files beside it, and json adds nothing.
    prometheus is refused at load: no exporter writes it.
    """

    enabled: bool = Field(
        False, description="Start the experiment-wide metrics collector"
    )
    collection_interval: int = Field(
        1,
        ge=1,
        le=3600,
        description="Seconds between the metrics collector's collection passes",
        examples=[1, 5, 30],
        json_schema_extra={"unit": "seconds"},
    )
    export_format: ExportFormat = Field(
        ExportFormat.JSON,
        description="Export format for metrics data",
        examples=["json", "csv"],
        json_schema_extra={"category": "output"},
    )

    @field_validator("export_format", mode="before")
    @classmethod
    def validate_export_format(cls, v):
        """Convert string to ExportFormat enum."""
        return create_enum_validator(ExportFormat)(cls, v)

    @field_validator("export_format")
    @classmethod
    def refuse_prometheus_export_format(cls, value: str) -> str:
        """Refuse prometheus, which no metrics exporter writes.

        Args:
            value: The format's value (the config keeps enum values).

        Returns:
            The format, unchanged.

        Raises:
            ValueError: If the format is prometheus.
        """
        if value == ExportFormat.PROMETHEUS:
            raise ValueError(
                "export_format 'prometheus' is not supported: no metrics exporter "
                "writes it (use json or csv)"
            )
        return value

    def start_collector(
        self,
        experiment_name: str,
        output_dir: Union[str, Path],
        resource_monitoring: bool = True,
    ) -> Optional["MetricsCollector"]:
        """Start the experiment-wide metrics collector this section asks for.

        Args:
            experiment_name: Name the collector records the experiment under.
            output_dir: Directory handed to the collector, made if missing;
                the collector writes nothing there, and the experiment's
                cleanup exports the final metrics to the experiment
                directory's metrics folder.
            resource_monitoring: Whether to start the collector's background
                collection thread, every collection_interval seconds.

        Returns:
            The collector, or None when enabled is false.
        """
        if not self.enabled:
            return None
        # Imported here: the config models do not import panther.core
        from panther.core.metrics import MetricsCollector

        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)
        collector = MetricsCollector(
            experiment_name=experiment_name,
            output_dir=output_path,
            collection_interval=float(self.collection_interval),
        )
        if resource_monitoring:
            collector.start_collection_thread(interval=float(self.collection_interval))
        return collector


class GlobalConfig(BaseConfig):
    """Shared settings applied across ALL tests in an experiment (logging, Docker, paths, progress, fast-fail, metrics, observers)."""

    version: str = Field("1.0", description="Configuration version")
    logging: LoggingConfig = Field(
        default_factory=LoggingConfig, description="Logging configuration"
    )
    paths: PathsConfig = Field(
        default_factory=PathsConfig, description="Paths configuration"
    )
    docker: DockerConfig = Field(
        default_factory=DockerConfig, description="Docker configuration"
    )
    progress: ProgressConfig = Field(
        default_factory=ProgressConfig, description="Progress configuration"
    )
    fast_fail: FastFailConfig = Field(
        default_factory=FastFailConfig, description="Fast-fail configuration"
    )
    metrics: MetricsConfig = Field(
        default_factory=MetricsConfig, description="Metrics configuration"
    )
    observers: ObserversConfig = Field(
        default_factory=ObserversConfig, description="Observer configurations"
    )

    def get_feature_log_level(self, feature: str) -> Optional[str]:
        """Get log level for a specific feature.

        Args:
            feature: Feature name

        Returns:
            Log level or None
        """
        if self.logging and self.logging.feature_levels:
            return getattr(self.logging.feature_levels, feature, None)
        return None

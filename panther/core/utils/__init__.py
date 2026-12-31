"""Utilities Module - Cross-Cutting Concerns for PANTHER.

Shared utilities used across the framework: logging, configuration
summarization, and feature registration.

Utility Groups:
    Logging:
        - `LoggerMixin` -- adds ``self.logger`` to any class
        - `LoggerFactory` -- standardized logger creation
        - `FeatureLoggerMixin` -- feature-scoped logging

    Configuration:
        - `ConfigSummarizer` -- compact config display
        - `log_omega_config_summary()` -- summarize OmegaConf to log

    Feature Registration:
        - `register_feature()` / `register_module_feature()` -- declare features
        - ``feature_registry`` -- global feature catalog

See Also:
    `panther.core.command_processor` -- CommandEventMixin re-exported here
    `panther.core.template` -- template utilities (imported separately to avoid circular deps)
"""

# Import key modules for easier access
# Note: docker_builder imports are handled separately to avoid circular imports


from ..command_processor.mixins.event_mixin import CommandEventMixin

# Docker mixins are imported directly to avoid circular imports
# Template renderers moved to avoid circular import - import directly from panther.core.template.template_renderer
from .config_summarizer import ConfigSummarizer, log_omega_config_summary
from .feature_logger_mixin import FeatureLoggerMixin, get_feature_logger
from .feature_registry import (
    feature_logger,
    feature_registry,
    register_feature,
    register_module_feature,
)
from .format_utils import compute_duration, format_json
from .logger_factory import LoggerFactory
from .logging_mixin import LoggerMixin

# Import new utilities
# CommandBuilder moved to avoid circular import - import directly from panther.core.command_processor.builders

# Define the public API
__all__ = [
    # "TemplateRenderer",  # Import directly from panther.core.template.template_renderer
    # "ServiceTemplateRenderer",  # Import directly from panther.core.template.template_renderer
    "LoggerMixin",
    "LoggerFactory",
    "FeatureLoggerMixin",
    "get_feature_logger",
    "ConfigSummarizer",
    "log_omega_config_summary",
    "feature_registry",
    "register_feature",
    "register_module_feature",
    "feature_logger",
    "CommandEventMixin",
    "format_json",
    "compute_duration",
    # "ServiceManagerDockerMixin",  # Import directly to avoid circular imports
    # "DockerOperationsMixin",      # Import directly to avoid circular imports
    # "ExecutionEnvironmentMixin",
    # "EnvironmentPluginMixin",
    # "ErrorHandlerMixin",  # Import directly to avoid circular imports
]

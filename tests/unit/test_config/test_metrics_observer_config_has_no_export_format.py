"""observers.metrics declares no export_format; the top-level metrics section does.

The top-level metrics.export_format selects the files the experiment's metrics
collector exports. The metrics observer took no export format, so the nested
field is not declared: a stale observers.metrics.export_format key is an
undeclared key, which the global config's section walk warns about at load.
"""

from panther.config.core.components.builders import GlobalConfigBuilder
from panther.config.core.models.global_config import MetricsConfig
from panther.config.core.models.observer import MetricsObserverConfig


def test_the_metrics_observer_config_declares_no_export_format():
    assert "export_format" not in MetricsObserverConfig.model_fields
    assert "export_format" in MetricsConfig.model_fields


def test_a_stale_nested_export_format_warns_at_load_and_loads():
    builder = GlobalConfigBuilder()

    config = builder.build(
        {"observers": {"metrics": {"export_format": "json", "publish_interval": 45}}},
        resolve_env=False,
    )

    assert config.observers.metrics.publish_interval == 45
    assert (
        "Unknown field 'export_format' in global configuration section "
        "'observers.metrics'"
    ) in builder.context.warnings

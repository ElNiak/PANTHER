"""Tests for observer config enums and constraints.

``observers.experiment.report_format`` is read where the experiment writes its
reports, during the real ``ExperimentManager.cleanup``, which runs here on a
manager made with ``__new__`` holding what cleanup reads. Docker is kept away
from any daemon.

Every number field of an observer refuses a YAML true or false with an error
that names the field, where it would otherwise load as 1 or 0.
"""

import collections
import logging
import types
import typing
from unittest.mock import patch

import pytest
from pydantic import ValidationError, field_validator

from panther.config.core.components.builders import GlobalConfigBuilder
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.observer import (
    BaseObserverConfig,
    ExperimentObserverConfig,
    LoggerObserverConfig,
    MetricsObserverConfig,
    ReportFormat,
    StorageFormat,
    StorageObserverConfig,
)
from panther.core.docker_builder import DockerBuilder
from panther.core.events.event_summarizer import EventImportance
from panther.core.exceptions.fast_fail import FastFailHandler
from panther.core.experiment_manager import ExperimentManager
from panther.core.metrics.metrics_collector import MetricsCollector
from panther.core.observer.factory import create_logger, get_observer_factory
from panther.core.observer.management.event_manager import EventManager

REPORT = "EXPERIMENT_REPORT.md"
SUMMARY = "experiment_summary.json"


class TestStorageFormatEnum:
    def test_valid_values(self):
        assert [f.value for f in StorageFormat] == ["json", "csv"]

    def test_storage_config_accepts_string(self):
        sc = StorageObserverConfig(storage_format="CSV")
        assert sc.storage_format == StorageFormat.CSV

    def test_storage_config_refuses_sqlite(self):
        with pytest.raises(ValueError, match="Invalid StorageFormat value 'sqlite'"):
            StorageObserverConfig(storage_format="sqlite")


class TestReportFormatEnum:
    def test_valid_values(self):
        assert [f.value for f in ReportFormat] == ["markdown", "json"]

    def test_experiment_config_accepts_string(self):
        ec = ExperimentObserverConfig(report_format="JSON")
        assert ec.report_format == ReportFormat.JSON

    def test_experiment_config_refuses_html(self):
        with pytest.raises(ValueError, match="Invalid ReportFormat value 'html'"):
            ExperimentObserverConfig(report_format="html")


class TestImportanceThresholdEnum:
    def test_logger_config_defaults_to_medium(self):
        assert LoggerObserverConfig().importance_threshold == "medium"

    def test_logger_config_accepts_string(self):
        lc = LoggerObserverConfig(importance_threshold="LOW")
        assert lc.importance_threshold == "low"

    def test_logger_config_refuses_loud(self):
        message = "Invalid EventImportanceThreshold value 'loud'"
        with pytest.raises(ValidationError, match=message):
            LoggerObserverConfig(importance_threshold="loud")
        lc = LoggerObserverConfig()
        with pytest.raises(ValidationError, match=message):
            lc.importance_threshold = "loud"

    def test_a_loaded_high_reaches_the_logger_observer_as_high(self, tmp_path):
        config = GlobalConfigBuilder().build(
            {"observers": {"logger": {"importance_threshold": "High"}}},
            resolve_env=False,
        )
        try:
            observer = create_logger(
                global_config=config,
                auto_register=False,
                output_file=str(tmp_path / "event_log.log"),
                log_to_console=False,
            )
        finally:
            # The factory keeps the last config it was given: give it the defaults
            get_observer_factory(GlobalConfig())

        assert observer.importance_threshold is EventImportance.HIGH


@pytest.fixture
def no_docker():
    """Keep the Docker cleanup step away from any real daemon."""
    with patch.object(
        DockerBuilder, "get_instance", side_effect=RuntimeError("no Docker here")
    ):
        yield


def report_files_after_cleanup(tmp_path, experiment):
    """Run the real cleanup with the given experiment observer section.

    Args:
        tmp_path: The test's temporary directory.
        experiment: The ``observers.experiment`` section of the configuration.

    Returns:
        The sorted names of the report files the cleanup wrote.
    """
    EventManager.reset_instance()
    logger = logging.getLogger("test_observer_config")
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logger
    manager.fast_fail_handler = FastFailHandler(enabled=True, logger=logger)
    manager.metrics_collector = MetricsCollector(
        experiment_name="report_format",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    manager.experiment_name = "report_format"
    manager.experiment_dir = tmp_path / "experiment"
    manager.experiment_dir.mkdir(parents=True, exist_ok=True)
    manager.global_config = GlobalConfig(observers={"experiment": experiment})
    manager.event_manager = EventManager.get_instance()

    manager.cleanup()

    return sorted(
        p.name for p in manager.experiment_dir.iterdir() if p.name in (REPORT, SUMMARY)
    )


class TestReportFormatReachesTheReports:
    def test_markdown_writes_the_report_beside_the_summary(self, tmp_path, no_docker):
        files = report_files_after_cleanup(tmp_path, {"report_format": "markdown"})

        assert files == [REPORT, SUMMARY]

    def test_json_writes_the_summary_alone(self, tmp_path, no_docker):
        files = report_files_after_cleanup(tmp_path, {"report_format": "json"})

        assert files == [SUMMARY]

    @pytest.mark.parametrize("report_format", ["markdown", "json"])
    def test_generate_report_false_writes_the_summary_alone(
        self, tmp_path, no_docker, report_format
    ):
        files = report_files_after_cleanup(
            tmp_path, {"generate_report": False, "report_format": report_format}
        )

        assert files == [SUMMARY]


def bound_refusal(field, word, bound):
    """Return the pattern of pydantic's refusal of a value past a field's bound.

    Args:
        field: The field's name.
        word: "greater" for a lower bound, "less" for an upper one.
        bound: The bound's value.

    Returns:
        A regular expression matching the field's name and its bound message,
        up to the bracket after the bound, so a bound of 1 does not match 10.
    """
    return rf"{field}\n\s+Input should be {word} than or equal to {bound} \["


class TestObserverConstraints:
    def test_priority_negative(self):
        with pytest.raises(
            ValidationError, match=bound_refusal("priority", "greater", 0)
        ):
            BaseObserverConfig(priority=-1)

    def test_priority_too_high(self):
        with pytest.raises(
            ValidationError, match=bound_refusal("priority", "less", 1000)
        ):
            BaseObserverConfig(priority=1001)

    def test_backup_count_negative(self):
        with pytest.raises(
            ValidationError, match=bound_refusal("backup_count", "greater", 0)
        ):
            LoggerObserverConfig(backup_count=-1)

    def test_buffer_size_zero(self):
        with pytest.raises(
            ValidationError, match=bound_refusal("buffer_size", "greater", 1)
        ):
            StorageObserverConfig(buffer_size=0)

    def test_flush_interval_zero(self):
        with pytest.raises(
            ValidationError, match=bound_refusal("flush_interval", "greater", 1)
        ):
            StorageObserverConfig(flush_interval=0)

    def test_batch_size_zero(self):
        with pytest.raises(
            ValidationError, match=bound_refusal("batch_size", "greater", 1)
        ):
            StorageObserverConfig(batch_size=0)

    def test_publish_interval_zero(self):
        with pytest.raises(
            ValidationError, match=bound_refusal("publish_interval", "greater", 1)
        ):
            MetricsObserverConfig(publish_interval=0)


# Each observer number field, with numeric text it accepts
NUMBER_FIELDS = [
    pytest.param(BaseObserverConfig, "priority", "100", id="base-priority"),
    pytest.param(ExperimentObserverConfig, "priority", "100", id="experiment-priority"),
    pytest.param(LoggerObserverConfig, "priority", "100", id="logger-priority"),
    pytest.param(MetricsObserverConfig, "priority", "100", id="metrics-priority"),
    pytest.param(StorageObserverConfig, "priority", "100", id="storage-priority"),
    pytest.param(LoggerObserverConfig, "backup_count", "5", id="backup-count"),
    pytest.param(
        MetricsObserverConfig, "publish_interval", "30", id="publish-interval"
    ),
    pytest.param(
        MetricsObserverConfig,
        "resource_collection_interval",
        "5",
        id="resource-collection-interval",
    ),
    pytest.param(
        MetricsObserverConfig,
        "metric_collection_interval",
        "10",
        id="metric-collection-interval",
    ),
    pytest.param(StorageObserverConfig, "buffer_size", "1000", id="buffer-size"),
    pytest.param(StorageObserverConfig, "flush_interval", "60", id="flush-interval"),
    pytest.param(StorageObserverConfig, "backup_interval", "600", id="backup-interval"),
    pytest.param(StorageObserverConfig, "batch_size", "100", id="batch-size"),
]

OBSERVER_MODELS = [
    BaseObserverConfig,
    ExperimentObserverConfig,
    LoggerObserverConfig,
    MetricsObserverConfig,
    StorageObserverConfig,
]

# A size that also takes text such as "10MB", with its own message
OWN_MESSAGE_FIELDS = ["max_file_size"]


def number_fields(model):
    """Return the names of a model's int and float fields, sorted.

    Args:
        model: An observer configuration model class.

    Returns:
        The sorted names of the fields whose annotation is exactly int or
        float, or a union with such a member, apart from the fields with
        their own message. A bool field is not one, and neither is a list of
        numbers such as percentiles.
    """
    names = []
    for name, field in model.model_fields.items():
        if name in OWN_MESSAGE_FIELDS:
            continue
        annotation = field.annotation
        origin = typing.get_origin(annotation)
        if origin is typing.Union or origin is types.UnionType:
            members = typing.get_args(annotation)
        else:
            members = (annotation,)
        if any(member is int or member is float for member in members):
            names.append(name)
    return sorted(names)


def observer_models():
    """Return every observer model the observer module defines, sorted by name.

    Returns:
        BaseObserverConfig and each subclass of it, at any depth, defined in
        the observer module; a subclass a test defines is left out.
    """
    found = []
    pending = [BaseObserverConfig]
    while pending:
        model = pending.pop()
        if model.__module__ == BaseObserverConfig.__module__:
            found.append(model)
        pending.extend(model.__subclasses__())
    return sorted(found, key=lambda model: model.__name__)


def without_the_shared_hook(model):
    """Return a subclass of a model whose shared integer-field check lets any value by.

    A validator a subclass defines under its parent's name replaces the
    parent's, so the subclass keeps only the model's own validators.

    Args:
        model: An observer configuration model class.

    Returns:
        The subclass.
    """

    class WithoutTheSharedHook(model):
        @field_validator("*", mode="before")
        @classmethod
        def refuse_boolean_in_integer_fields(cls, value):
            return value

    return WithoutTheSharedHook


def fields_loading_a_boolean(model, flag):
    """Return the number fields of a model that do not refuse a flag by name.

    Args:
        model: An observer configuration model class.
        flag: True or False.

    Returns:
        Each number field, with "at construction" or "on assignment", where
        the model accepts the flag or refuses it without "<field> must be a
        number, got <flag>".
    """
    loading = []
    for field in number_fields(model):
        refusal = f"{field} must be a number, got {flag}"
        for where, build in (
            ("at construction", lambda: model(**{field: flag})),
            ("on assignment", lambda: setattr(model(), field, flag)),
        ):
            try:
                build()
            except ValidationError as error:
                if refusal not in str(error):
                    loading.append(f"{field} {where}")
            else:
                loading.append(f"{field} {where}")
    return loading


class TestNumberFieldsRefuseBooleans:
    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize("model, field, _text", NUMBER_FIELDS)
    def test_a_boolean_is_refused_with_the_field_named(self, model, field, _text, flag):
        refusal = f"{field} must be a number, got {flag}"

        with pytest.raises(ValidationError, match=refusal):
            model(**{field: flag})
        config = model()
        with pytest.raises(ValidationError, match=refusal):
            setattr(config, field, flag)

    @pytest.mark.parametrize("model, field, text", NUMBER_FIELDS)
    def test_numeric_text_still_loads(self, model, field, text):
        value = getattr(model(**{field: text}), field)

        assert type(value) is int
        assert value == int(text)

    @pytest.mark.parametrize(
        "percentiles",
        [
            pytest.param(lambda: {True, 50}, id="set"),
            pytest.param(lambda: frozenset([True]), id="frozenset"),
            pytest.param(lambda: collections.deque([50, True]), id="deque"),
            pytest.param(lambda: (p for p in [50, True]), id="generator"),
        ],
    )
    def test_a_boolean_percentile_is_refused_in_any_collection(self, percentiles):
        with pytest.raises(
            ValidationError, match="each percentile must be a number, got True"
        ):
            MetricsObserverConfig(percentiles=percentiles())

    def test_percentiles_given_as_a_generator_still_load(self):
        config = MetricsObserverConfig(percentiles=(p for p in [50, 99]))

        assert config.percentiles == [50, 99]

    def test_the_model_list_names_every_observer_model(self):
        assert observer_models() == sorted(
            OBSERVER_MODELS, key=lambda model: model.__name__
        )

    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize("model", OBSERVER_MODELS, ids=lambda model: model.__name__)
    def test_every_number_field_refuses_a_boolean(self, model, flag):
        assert number_fields(model), f"{model.__name__} declares no number field"
        assert fields_loading_a_boolean(model, flag) == []

    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize("model", OBSERVER_MODELS, ids=lambda model: model.__name__)
    def test_each_models_own_validators_refuse_a_boolean_without_the_shared_hook(
        self, model, flag
    ):
        assert fields_loading_a_boolean(without_the_shared_hook(model), flag) == []

    def test_without_the_shared_hook_an_unlisted_integer_field_loads_a_boolean(self):
        # The control of the test above: the subclass really lets the shared
        # check go, so a field no model's own validator lists loads True as 1.
        class WithAnUnlistedField(BaseObserverConfig):
            unlisted: int = 0

        with pytest.raises(ValidationError, match="unlisted must be a number"):
            WithAnUnlistedField(unlisted=True)
        assert without_the_shared_hook(WithAnUnlistedField)(unlisted=True).unlisted == 1

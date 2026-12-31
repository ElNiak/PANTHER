"""A test logger whose name holds "http" keeps the feature its other words give it.

A test case's loggers are named from the user's test name: ``ITestCase`` names
one ``<class name>.<test name>``, which is ``TestCase.<test name>`` because the
run's test case class is named ``TestCase``, and ``TestCaseBase`` names the next
one after the test name with its leading and trailing whitespace stripped and
then every character outside ``[a-zA-Z0-9_]`` made "_", prefixed with
``<index>_`` when the test has an index. ``LoggerFactory`` gives each the
feature ``feature_registry.detect_feature`` returns for its name. When the
feature levels are applied before the test case is built, as
``ExperimentManager`` does, only the ``TestCase.<test name>`` logger keeps a
console level set by a ``feature_levels`` entry for that feature:
``TestCaseBase`` sets its own logger's level, and gives it a console handler, at
the experiment's global level. ``LoggerFactory`` has already marked that logger
as its own, though, so a later ``LoggerFactory.update_all_feature_levels`` call,
such as the one the next ``ExperimentManager`` built in the same process makes,
moves its console handler too (and its file handlers when that experiment's
``logging.debug_file_logging`` is off: ``ExperimentManager`` loads that setting
before it calls the update) to the level set for the feature its own name
gives, leaving the logger's own level unchanged. The registry tries "http" only
after every other feature's patterns, so "http" decides the feature only for a
name that holds no other pattern.
"""

import logging

import pytest

from panther.config.core.components.builders import GlobalConfigBuilder
from panther.config.core.models import experiment as experiment_models
from panther.core.test_cases.base import test_case_base
from panther.core.utils.feature_registry import feature_registry


class _NoOpCase(test_case_base.TestCaseBase):
    """A test case that does nothing, built only for the loggers it names."""

    def run(self):
        """Run nothing."""

    def deploy_services(self):
        """Deploy nothing."""

    def execute_steps(self):
        """Execute nothing."""

    def validate_assertions(self):
        """Validate nothing."""


# Named as the run's class is, so ITestCase names its logger "TestCase.<name>"
named_test_case = type("TestCase", (_NoOpCase,), {})


def build_case(tmp_path, name, index):
    """Build a test case for ``name`` at ``index``, as ExperimentManager does."""
    test_config = experiment_models.TestConfig(
        name=name,
        network_environment={"type": "docker_compose"},
        services={
            "server": {
                "name": "server",
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
            }
        },
    )
    global_config = GlobalConfigBuilder().build({}, resolve_env=True)
    return named_test_case(test_config, global_config, None, tmp_path, test_index=index)


CASES = [
    # (test name, index, feature of "<index>_<name>", feature of "TestCase.<name>")
    ("HTTP GET test", 0, "test_execution", "test_execution"),
    ("http error handling", 1, "error_handling", "test_execution"),
    ("aiohttp server test", 2, "test_execution", "test_execution"),
    ("http validation", 3, "validation_checks", "test_execution"),
    ("http metrics", 4, "metrics_collection", "metrics_collection"),
    ("http get", 5, "protocol_communication", "test_execution"),
    ("HTTP/2 smoke", 6, "protocol_communication", "test_execution"),
]


@pytest.mark.parametrize(
    "name, index, indexed_feature, class_feature",
    CASES,
    ids=[case[0] for case in CASES],
)
def test_a_test_logger_named_with_http_keeps_its_other_feature(
    tmp_path, name, index, indexed_feature, class_feature
):
    """Both loggers a test case names get the feature their non-http words give."""
    case = build_case(tmp_path, name, index)
    class_logger = logging.Logger.manager.loggerDict[f"TestCase.{name}"]
    try:
        assert case.logger.name.startswith(f"{index}_")
        assert feature_registry.detect_feature(case.logger.name) == indexed_feature
        assert feature_registry.detect_feature(class_logger.name) == class_feature
    finally:
        for logger in (case.logger, class_logger):
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


@pytest.mark.parametrize(
    "name, feature",
    [
        ("0_http_workflow_tracker", "protocol_communication"),
        ("workflow_tracker", "experiment_workflow"),
    ],
)
def test_workflow_tracker_is_tried_after_http_in_the_fallback_patterns(name, feature):
    """A name holding "http" and "workflow_tracker" keeps the feature "http" gives it.

    Both are fallback patterns, "http" registered first, so the name maps as it did
    before either became a registry pattern; "workflow_tracker" alone still gives
    experiment_workflow.
    """
    assert feature_registry.detect_feature(name) == feature

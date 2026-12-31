"""The feature registry gives each logger a run names the feature it is about.

``feature_registry.detect_feature`` returns the first feature, in registration
order, with a pattern found in a logger's name. A feature whose names also hold
a more general feature's word is registered before that feature: the Compose
port manager before docker_compose's "compose", the Docker environments before
docker_operations' "docker", the storage observer before event_system's
"observer", the output aggregator before file_operations' "output", the Ivy
tester before service_managers' "service", and the environment and protocol
plugins before plugin_loading's "plugin". The workflow tracker's own logger is
mapped directly, because its name holds event_system's "observer" and "state". A
``LoggerMixin`` logger, named ``<module>.<class>``, takes the feature the
registry returns for that name, so its level at creation and the level
``update_all_feature_levels`` gives it later come from the same feature.
"""

import importlib.util
import logging
from unittest.mock import patch

import pytest

from panther.core.utils.feature_registry import feature_registry
from panther.core.utils.logging_mixin import LoggerMixin

ENVIRONMENTS = "panther.plugins.environments"
EXECUTION = f"{ENVIRONMENTS}.execution_environment"
NETWORK = f"{ENVIRONMENTS}.network_environment"

# (logger name, feature): names the code of a run gives its loggers, read from
# the module, class and literal names it logs under and from the shipped
# configs' test names.
RUN_LOGGERS = [
    ("panther.core.command_processor.utils.command_utils", "command_generation"),
    (
        "panther.core.template.template_renderer.ServiceTemplateRenderer",
        "template_rendering",
    ),
    (
        f"{NETWORK}.docker_compose.docker_compose.DockerComposeEnvironment",
        "docker_compose",
    ),
    ("DockerComposePortManager", "port_management"),
    (
        f"{NETWORK}.localhost_single_container.localhost_single_container"
        ".LocalhostSingleContainerEnvironment",
        "localhost_container",
    ),
    ("panther.core.docker_builder.docker_builder.DockerBuilder", "docker_operations"),
    (
        "panther.config.core.components.builders.GlobalConfigBuilder",
        "config_processing",
    ),
    ("StorageObserver_1", "data_storage"),
    ("panther.core.observer.management.event_manager.EventManager", "event_system"),
    ("panther.core.outputs.output_aggregator", "output_aggregation"),
    ("panther.plugins.core.plugin_loader_utils.PluginManagerUtils", "file_operations"),
    (
        "panther.plugins.services.iut.quic.picoquic.picoquic.PicoquicServiceManager",
        "service_managers",
    ),
    (
        "panther.plugins.services.testers.panther_ivy.panther_ivy"
        ".PantherIvyServiceManager",
        "ivy_operations",
    ),
    ("TestCase.QUIC Client-Server Communication Test", "quic_services"),
    (f"{NETWORK}.shadow_ns.shadow_ns.ShadowNsEnvironment", "shadow_ns"),
    (f"{EXECUTION}.memcheck.memcheck.MemcheckEnvironment", "execution_environment"),
    (f"{EXECUTION}.strace.strace.StraceEnvironment", "execution_environment"),
    # The logger of a protocol's manager, which no run creates yet
    (
        "panther.plugins.protocols.client_server.bgp.bgp.BGPProtocol",
        "protocol_communication",
    ),
    ("0_Minip_Client_Server_Random_Communication_Test", "protocol_communication"),
    ("PluginCatalog", "plugin_loading"),
    ("panther.core.reporting.experiment_reporter", "metrics_collection"),
    ("panther.core.reporting.result_serialization", "result_processing"),
    ("panther.core.exceptions.fast_fail", "error_handling"),
    (
        "panther.core.observer.workflow.workflow_tracker.WorkflowStateTracker",
        "experiment_workflow",
    ),
]

# (feature, closest name): features no module or class logger of a shipped run
# takes yet, each with the reason and with the run logger whose name comes closest
# to it, which an earlier feature takes. A closest name of None gives the feature
# no check of its own, and one that RUN_LOGGERS also lists adds none. The names of
# many shipped tests, nearly a third, hold the words of all but
# certificate_management, most of them test_execution's, so the test's own loggers
# detect as these features.
NO_RUN_LOGGER_YET = [
    # Each shipped network environment has a feature of its own; only the
    # environments' base and interface classes hold "network_environment" alone.
    (
        "network_environments",
        f"{NETWORK}.docker_compose.docker_compose.DockerComposeEnvironment",
    ),
    # No logger handles certificates, so no name comes close: once one does, name
    # it in RUN_LOGGERS and drop this entry, which no test does for you.
    ("certificate_management", None),
    # Only exception classes and the base resolver hold "network" without an
    # earlier feature's word.
    ("network_setup", "DockerComposeNetworkResolver"),
    # Outside the web application, only a test's own loggers hold "test" or
    # "experiment" without an earlier feature's word.
    ("test_execution", "TestCase.QUIC Client-Server Communication Test"),
    # The validators' names all hold "config".
    (
        "validation_checks",
        "panther.config.core.components.validators.ConfigValidator",
    ),
]


def registry_as_imported():
    """Return the registry a fresh import of the feature registry module builds.

    The shared registry also holds any feature a test registered earlier in the
    same process; a fresh copy of the module holds only the features PANTHER
    registers. The logger the copy creates is dropped and its own handlers are
    closed. The statistics handler every logger shares is removed but not closed:
    closing it would stop the statistics of every other logger.
    """
    source = importlib.util.find_spec("panther.core.utils.feature_registry").origin
    name = "feature_registry_names_every_feature"
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    copy_logger = logging.getLogger(name)
    for handler in list(copy_logger.handlers):
        copy_logger.removeHandler(handler)
        if not getattr(handler, "_panther_shared", False):
            handler.close()
    logging.Logger.manager.loggerDict.pop(name, None)
    return module.feature_registry


@pytest.mark.parametrize(
    "name, feature", RUN_LOGGERS, ids=[name for name, _ in RUN_LOGGERS]
)
def test_a_run_logger_name_gets_its_feature(name, feature):
    """The registry gives a run's logger the feature its name is about."""
    assert feature_registry.detect_feature(name) == feature


@pytest.mark.parametrize("word", ["reports", "exports", "imports", "supports"])
def test_a_name_that_only_ends_in_ports_is_not_the_port_managers(word):
    """A word such as "reports" does not give a logger the port manager's feature."""
    assert feature_registry.detect_feature(f"panther.core.{word}") != "port_management"


@pytest.mark.parametrize(
    "name",
    [
        "ReportManager",
        "ExportManager",
        "ImportManager",
        "TransportManager",
        "SupportManager",
        "panther.core.reporting.report_manager",
        "panther.core.export_manager",
        "TestCase.Report_Manager Test",
    ],
)
def test_a_manager_whose_name_ends_in_port_is_not_the_port_managers(name):
    """A manager such as ReportManager does not take the port manager's feature."""
    assert feature_registry.detect_feature(name) != "port_management"


def test_the_port_managers_module_takes_its_feature_too():
    """The port manager's module name takes the feature its class logger takes."""
    module = f"{NETWORK}.docker_compose.docker_compose_port_manager"

    assert feature_registry.detect_feature(module) == "port_management"


def test_every_registry_feature_names_a_run_logger():
    """Each registry feature reaches a run logger, except the ones listed as not yet.

    A listed feature fails too once a name in RUN_LOGGERS, or the one the list
    gives as the closest, takes it. The test does not see a logger neither list
    names: a listed feature without a closest name, certificate_management, passes
    until RUN_LOGGERS names a logger that takes it.
    """
    registry = registry_as_imported()
    not_yet = [feature for feature, _ in NO_RUN_LOGGER_YET]
    names = [name for name, _ in RUN_LOGGERS]
    names += [closest for _, closest in NO_RUN_LOGGER_YET if closest is not None]
    reached = {registry.detect_feature(name) for name in names}

    assert [
        feature
        for feature in registry.features()
        if feature not in reached and feature not in not_yet
    ] == []
    assert [feature for feature in not_yet if feature in reached] == []


def test_a_mixin_logger_is_given_the_registry_feature():
    """A LoggerMixin class asks for its logger with the registry's own answer.

    The registry is made to answer with a feature no pattern gives, so a feature
    the mixin works out for itself fails, even one the registry would agree with.
    """
    module = f"{EXECUTION}.strace.strace"
    name = f"{module}.StraceEnvironment"
    strace_environment = type("StraceEnvironment", (LoggerMixin,), {})
    strace_environment.__module__ = module

    with (
        patch.object(
            feature_registry, "detect_feature", return_value="the registry's answer"
        ) as detect_feature,
        patch(
            "panther.core.utils.feature_logger_mixin.LoggerFactory.get_feature_logger"
        ) as get_feature_logger,
    ):
        strace_environment()

    detect_feature.assert_called_once_with(name)
    get_feature_logger.assert_called_once_with(name, "the registry's answer")

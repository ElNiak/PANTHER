"""Plugin validation reads every test's services through ``get_all_services``.

``PluginCatalog.validate_experiment_plugins`` collects the IUT and tester plugins
an experiment needs from ``ExperimentConfig.get_all_services()``, which keys each
service by ``"<test>/<service>"``. Two tests may name a service alike, and the
test name keeps them apart. Each service's plugin is looked up under its
implementation type. A plugin named under the other type is reported once for
each service that names it, with the role the service gives it, the value it
wrote and the implementation type it must write; a plugin no service can use is
reported with the types it has, in words, and a request for an IUT or tester
plugin. A test's environments are checked too: a plugin that its section cannot
use is reported once for each test that names it, with the types it has. An
experiment refuses two tests of one name when it is built and when its tests are
assigned.
"""

import pytest
from pydantic import ValidationError

import panther.config.core.models.experiment as experiment_models
from panther.plugins.core.plugin_catalog import PluginCatalog
from panther.plugins.core.structures.plugin_manifest import PluginManifest
from panther.plugins.core.structures.plugin_type import PluginType


def one_server_test(
    name, implementation, kind="iut", network="docker_compose", execution=()
):
    """Return a test whose only service, ``server``, runs ``implementation``."""
    return experiment_models.TestConfig(
        name=name,
        network_environment={"type": network},
        execution_environment=[{"type": entry} for entry in execution],
        services={
            "server": {
                "implementation": {"name": implementation, "type": kind},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
            }
        },
    )


@pytest.fixture
def catalog():
    """A catalog holding picoquic and docker_compose only."""
    catalog = PluginCatalog()
    catalog.catalog = {
        "iut:picoquic": PluginManifest(
            name="picoquic", version="1.0.0", type=PluginType.IUT
        ),
        "network_environment:docker_compose": PluginManifest(
            name="docker_compose",
            version="1.0.0",
            type=PluginType.NETWORK_ENVIRONMENT,
        ),
    }
    return catalog


def test_get_all_services_keys_each_service_by_its_test():
    """Two tests' ``server`` services are two entries, one per test."""
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test("first", "picoquic"),
            one_server_test("second", "quiche"),
        ]
    )

    services = config.get_all_services()

    assert {key: service.implementation.name for key, service in services.items()} == {
        "first/server": "picoquic",
        "second/server": "quiche",
    }


def test_validation_reports_a_missing_iut_of_any_test(catalog):
    """A missing IUT in the second test is reported though both name it server."""
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test("first", "picoquic"),
            one_server_test("second", "no_such_iut"),
        ]
    )

    is_valid, errors = catalog.validate_experiment_plugins(config)

    assert is_valid is False
    assert errors == ["Required IUT implementation plugin 'no_such_iut' not found"]


def test_validation_reads_the_services_get_all_services_returns(catalog, monkeypatch):
    """The services validation checks are the ones get_all_services returns."""
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "picoquic")]
    )
    extra = one_server_test("other", "only_in_get_all_services").services["server"]
    monkeypatch.setattr(
        experiment_models.ExperimentConfig,
        "get_all_services",
        lambda self: {"first/server": config.tests[0].services["server"], "x": extra},
    )

    is_valid, errors = catalog.validate_experiment_plugins(config)

    assert is_valid is False
    assert errors == [
        "Required IUT implementation plugin 'only_in_get_all_services' not found"
    ]


def test_validation_reports_a_missing_iut_once_for_all_services_naming_it(catalog):
    """A missing IUT named by two tests' services gives one message."""
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test("first", "no_such_iut"),
            one_server_test("second", "no_such_iut"),
        ]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        ["Required IUT implementation plugin 'no_such_iut' not found"],
    )


def test_validation_tells_a_tester_service_naming_an_iut_plugin_to_write_iut(catalog):
    """An IUT plugin named by a tester service names the service and 'iut'."""
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "picoquic", kind="testers")]
    )

    is_valid, errors = catalog.validate_experiment_plugins(config)

    assert is_valid is False
    assert errors == [
        "Service 'first/server' names 'picoquic' as a tester (implementation.type "
        "'testers'), but 'picoquic' is an IUT plugin: set implementation.type to "
        "'iut'"
    ]


def test_validation_tells_an_iut_service_naming_a_tester_plugin_to_write_testers():
    """A tester plugin named by an IUT service names the config's 'testers'."""
    catalog = PluginCatalog()
    catalog.catalog = {
        "tester:panther_ivy": PluginManifest(
            name="panther_ivy", version="1.0.0", type="tester"
        ),
        "network_environment:docker_compose": PluginManifest(
            name="docker_compose", version="1.0.0", type="network_environment"
        ),
    }
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "panther_ivy")]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Service 'first/server' names 'panther_ivy' as an IUT "
            "(implementation.type 'iut'), but 'panther_ivy' is a tester plugin: "
            "set implementation.type to 'testers'"
        ],
    )


def test_validation_reports_each_service_naming_a_plugin_under_the_other_type(
    catalog,
):
    """Two tests' services naming picoquic as a tester give a message each."""
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test("first", "picoquic", kind="testers"),
            one_server_test("second", "picoquic", kind="testers"),
        ]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Service 'first/server' names 'picoquic' as a tester "
            "(implementation.type 'testers'), but 'picoquic' is an IUT plugin: "
            "set implementation.type to 'iut'",
            "Service 'second/server' names 'picoquic' as a tester "
            "(implementation.type 'testers'), but 'picoquic' is an IUT plugin: "
            "set implementation.type to 'iut'",
        ],
    )


def test_validation_reads_a_plugins_type_from_its_catalog_id_not_its_manifest():
    """Id ``iut:quiche`` makes quiche an IUT plugin; its manifest says tester."""
    catalog = PluginCatalog()
    catalog.catalog = {
        "iut:quiche": PluginManifest(name="quiche", version="1.0.0", type="tester"),
        "network_environment:docker_compose": PluginManifest(
            name="docker_compose", version="1.0.0", type="network_environment"
        ),
    }
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "quiche", kind="testers")]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Service 'first/server' names 'quiche' as a tester (implementation.type "
            "'testers'), but 'quiche' is an IUT plugin: set implementation.type to "
            "'iut'"
        ],
    )


def test_validation_names_every_type_of_a_plugin_no_service_can_use():
    """A plugin registered under every non-service type lists them all, sorted.

    The types are held in a set: with five of them, set order matches sorted
    order for about one hash seed in 120, so a dropped sort fails here.
    """
    catalog = PluginCatalog()
    catalog.catalog = {
        f"{plugin_type}:legacy": PluginManifest(
            name="legacy", version="1.0.0", type=plugin_type
        )
        for plugin_type in (
            "service",
            "protocol",
            "observer",
            "network_environment",
            "execution_environment",
        )
    }
    catalog.catalog["network_environment:docker_compose"] = PluginManifest(
        name="docker_compose", version="1.0.0", type="network_environment"
    )
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "legacy")]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Service 'first/server' names 'legacy' as an IUT (implementation.type "
            "'iut'), but 'legacy' is not an IUT or tester plugin (it is registered "
            "as an execution environment plugin, a network environment plugin, an "
            "observer plugin, a protocol plugin and a legacy service plugin): name "
            "an IUT or tester plugin in implementation.name"
        ],
    )


def test_validation_reads_a_services_plugin_types_from_the_catalog_ids_name_part():
    """Id ``iut:x-1`` with a manifest named ``x`` is plugin x-1, an IUT plugin.

    Setup looks a service's plugin up by id, so ``x`` is missing, and ``x-1``
    named as a tester is told to write 'iut'.
    """
    catalog = PluginCatalog()
    catalog.catalog = {
        "iut:x-1": PluginManifest(name="x", version="1.0.0", type="iut"),
        "network_environment:docker_compose": PluginManifest(
            name="docker_compose", version="1.0.0", type="network_environment"
        ),
    }
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test("first", "x"),
            one_server_test("second", "x-1", kind="testers"),
        ]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Required IUT implementation plugin 'x' not found",
            "Service 'second/server' names 'x-1' as a tester (implementation.type "
            "'testers'), but 'x-1' is an IUT plugin: set implementation.type to "
            "'iut'",
        ],
    )


def test_validation_matches_an_environment_plugin_by_its_manifest_name():
    """Control: an environment whose id names it otherwise is found by name."""
    catalog = PluginCatalog()
    catalog.catalog = {
        "iut:picoquic": PluginManifest(name="picoquic", version="1.0.0", type="iut"),
        "network_environment:compose-v2": PluginManifest(
            name="docker_compose", version="1.0.0", type="network_environment"
        ),
    }
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "picoquic")]
    )

    assert catalog.validate_experiment_plugins(config) == (True, [])


def test_validation_reports_each_test_whose_network_environment_is_no_such_plugin(
    catalog,
):
    """Two tests naming picoquic get a message each; a missing name gets one."""
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test("first", "picoquic", network="picoquic"),
            one_server_test("second", "picoquic", network="no_such_network"),
            one_server_test("third", "picoquic", network="no_such_network"),
            one_server_test("fourth", "picoquic", network="picoquic"),
        ]
    )

    def refusal(test):
        return (
            f"Test '{test}' names 'picoquic' as its network environment "
            "(network_environment.type), but 'picoquic' is not a network "
            "environment plugin (it is registered as an IUT plugin): name a "
            "network environment plugin in network_environment.type"
        )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            refusal("first"),
            "Required network environment plugin 'no_such_network' not found",
            refusal("fourth"),
        ],
    )


def test_validation_reports_each_test_whose_execution_environment_is_no_such_plugin(
    catalog,
):
    """Each of two tests is named with the wrong plugin it lists itself."""
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test("first", "picoquic", execution=["docker_compose"]),
            one_server_test("second", "picoquic", execution=["picoquic"]),
        ]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Test 'first' names 'docker_compose' as an execution environment "
            "(execution_environment.type), but 'docker_compose' is not an execution "
            "environment plugin (it is registered as a network environment plugin): "
            "name an execution environment plugin in execution_environment.type",
            "Test 'second' names 'picoquic' as an execution environment "
            "(execution_environment.type), but 'picoquic' is not an execution "
            "environment plugin (it is registered as an IUT plugin): name an "
            "execution environment plugin in execution_environment.type",
        ],
    )


def test_validation_reports_a_missing_name_once_for_each_environment_section(catalog):
    """One unknown name in both sections of a test gives a message for each."""
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test(
                "first", "picoquic", network="no_such", execution=["no_such"]
            )
        ]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Required network environment plugin 'no_such' not found",
            "Required execution environment plugin 'no_such' not found",
        ],
    )


def test_validation_reads_an_environments_types_from_its_manifest_names_ids():
    """Ids ``iut:x-1`` and ``tester:x-2``, both of manifest ``x``, are x's types.

    The manifests' own type says network environment; the ids decide.
    """
    catalog = PluginCatalog()
    catalog.catalog = {
        "tester:x-2": PluginManifest(
            name="x", version="1.0.0", type="network_environment"
        ),
        "iut:x-1": PluginManifest(
            name="x", version="1.0.0", type="network_environment"
        ),
        "iut:picoquic": PluginManifest(name="picoquic", version="1.0.0", type="iut"),
    }
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "picoquic", network="x")]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Test 'first' names 'x' as its network environment "
            "(network_environment.type), but 'x' is not a network environment "
            "plugin (it is registered as an IUT plugin and a tester plugin): name "
            "a network environment plugin in network_environment.type"
        ],
    )


@pytest.mark.parametrize(
    "section,sections",
    [
        ("network_environment", {"network": "shared"}),
        ("execution_environment", {"execution": ["shared"]}),
    ],
    ids=["network", "execution"],
)
def test_validation_accepts_a_name_also_registered_as_the_environment(
    catalog, section, sections
):
    """Control: a plugin of another type that shares the name does no harm."""
    for plugin_type in (section, "protocol"):
        catalog.catalog[f"{plugin_type}:shared"] = PluginManifest(
            name="shared", version="1.0.0", type=plugin_type
        )
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "picoquic", **sections)]
    )

    assert catalog.validate_experiment_plugins(config) == (True, [])


def test_validation_checks_an_execution_environment_by_its_own_section(catalog):
    """Only strace is accepted there; the network environment is refused too."""
    catalog.catalog["execution_environment:strace"] = PluginManifest(
        name="strace", version="1.0.0", type="execution_environment"
    )
    config = experiment_models.ExperimentConfig(
        tests=[
            one_server_test(
                "first",
                "picoquic",
                execution=["strace", "docker_compose", "picoquic", "no_such"],
            )
        ]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Test 'first' names 'docker_compose' as an execution environment "
            "(execution_environment.type), but 'docker_compose' is not an execution "
            "environment plugin (it is registered as a network environment plugin): "
            "name an execution environment plugin in execution_environment.type",
            "Test 'first' names 'picoquic' as an execution environment "
            "(execution_environment.type), but 'picoquic' is not an execution "
            "environment plugin (it is registered as an IUT plugin): name an "
            "execution environment plugin in execution_environment.type",
            "Required execution environment plugin 'no_such' not found",
        ],
    )


@pytest.mark.parametrize(
    "plugin_type,kind",
    [
        ("network_environment", "a network environment plugin"),
        ("tester", "a tester plugin"),
        ("service", "a legacy service plugin"),
        ("protocol", "a protocol plugin"),
        ("observer", "an observer plugin"),
        ("unlisted", "a plugin of type 'unlisted'"),
    ],
)
def test_validation_refuses_an_execution_environment_of_any_other_type(
    catalog, plugin_type, kind
):
    """The refusal names the plugin's type, one it has no phrase for included."""
    catalog.catalog[f"{plugin_type}:other"] = PluginManifest(
        name="other", version="1.0.0", type=plugin_type
    )
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "picoquic", execution=["other"])]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Test 'first' names 'other' as an execution environment "
            "(execution_environment.type), but 'other' is not an execution "
            f"environment plugin (it is registered as {kind}): name an execution "
            "environment plugin in execution_environment.type"
        ],
    )


def test_validation_names_a_legacy_service_plugin_and_asks_for_another():
    """A legacy ``service:`` plugin reads as one, with the action to take."""
    catalog = PluginCatalog()
    catalog.catalog = {
        "service:legacy": PluginManifest(
            name="legacy", version="1.0.0", type="service"
        ),
        "network_environment:docker_compose": PluginManifest(
            name="docker_compose", version="1.0.0", type="network_environment"
        ),
    }
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "legacy", kind="testers")]
    )

    assert catalog.validate_experiment_plugins(config) == (
        False,
        [
            "Service 'first/server' names 'legacy' as a tester (implementation.type "
            "'testers'), but 'legacy' is not an IUT or tester plugin (it is "
            "registered as a legacy service plugin): name an IUT or tester plugin "
            "in implementation.name"
        ],
    )


def test_validation_accepts_a_plugin_named_under_its_own_type(catalog):
    """Control: picoquic named by an IUT service raises no error.

    A check that matches plugin names only accepts this config too.
    """
    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("first", "picoquic")]
    )

    assert catalog.validate_experiment_plugins(config) == (True, [])


def test_an_experiment_refuses_two_tests_of_one_name():
    """Two tests of one name are refused when built and when assigned."""
    with pytest.raises(ValidationError, match="Test names must be unique"):
        experiment_models.ExperimentConfig(
            tests=[
                one_server_test("same", "picoquic"),
                one_server_test("same", "no_such_iut"),
            ]
        )

    config = experiment_models.ExperimentConfig(
        tests=[one_server_test("same", "picoquic")]
    )
    with pytest.raises(ValidationError, match="Test names must be unique"):
        config.tests = [
            one_server_test("same", "picoquic"),
            one_server_test("same", "no_such_iut"),
        ]

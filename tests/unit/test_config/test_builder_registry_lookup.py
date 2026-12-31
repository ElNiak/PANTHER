"""Tests for registry-first lookup in ExperimentBuilder._build_network_environment."""

from unittest.mock import patch

import pytest

from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.models.environment import NetworkEnvironmentConfig


class TestBuilderRegistryLookup:
    """Test _build_network_environment uses schema registry first."""

    @pytest.fixture
    def builder(self):
        b = ExperimentBuilder()
        b.reset_context()
        return b

    def test_falls_back_to_hardcoded_docker_compose(self, builder):
        """Without registry, falls back to hardcoded DockerComposeConfig."""
        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=None,
        ):
            result = builder._build_network_environment({"type": "docker_compose"})
            assert result is not None

    def test_uses_registry_when_available(self, builder):
        """If registry has a config model, validate via it and return dict."""

        class FakeEnvConfig(NetworkEnvironmentConfig):
            type: str = "custom_env"

        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=FakeEnvConfig,
        ):
            result = builder._build_network_environment({"type": "custom_env"})
            assert isinstance(result, dict)
            assert result["type"] == "custom_env"

    def test_unknown_type_uses_base_class(self, builder):
        """Unknown env type with no registry match returns raw dict."""
        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=None,
        ):
            result = builder._build_network_environment({"type": "totally_unknown"})
            assert isinstance(result, dict)
            assert result["type"] == "totally_unknown"

    def test_an_execution_environment_gets_its_plugin_defaults_before_registration(
        self, builder
    ):
        """A builder used before any plugin module registered its class.

        memcheck's output_format default is "xml" and helgrind's "text"; the
        base default "json" would run memcheck without XML and is refused by
        helgrind's own validator when the plugin is created.
        """
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        resolver_path = "panther.plugins.core.plugin_config_resolver"
        test = {
            "name": "test1",
            "network_environment": {"type": "docker_compose"},
            "execution_environment": [{"type": "memcheck"}, {"type": "helgrind"}],
            "services": {
                "server": {
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                },
            },
        }
        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=None,
        ):
            with patch(
                f"{resolver_path}.get_plugin_config_resolver",
                return_value=PluginConfigResolver(),
            ):
                experiment = builder.build({"tests": [test]})

        [built] = experiment.tests
        assert [entry.output_format for entry in built.execution_environment] == [
            "xml",
            "text",
        ]
        # The other parts of the test may warn without a registry; the
        # execution environments do not.
        assert [
            warning
            for warning in builder.context.warnings
            if "execution environment" in warning
        ] == []

    def test_resolver_also_tries_registry(self):
        """PluginConfigResolver.resolve_service_config_class checks registry first."""
        from panther.config.core.models.service import ServiceConfig
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        class FakeServiceConfig(ServiceConfig):
            pass

        resolver = PluginConfigResolver()

        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=FakeServiceConfig,
        ):
            result = resolver.resolve_service_config_class("iut", "quic", "fake_impl")
            assert result is FakeServiceConfig


SHIPPED_ENVIRONMENTS = [
    ("docker_compose", "network_environment"),
    ("localhost_single_container", "network_environment"),
    ("shadow_ns", "network_environment"),
    ("gdb", "execution_environment"),
    ("gperf_cpu", "execution_environment"),
    ("gperf_heap", "execution_environment"),
    ("helgrind", "execution_environment"),
    ("iterations", "execution_environment"),
    ("memcheck", "execution_environment"),
    ("strace", "execution_environment"),
]


class TestResolverFallsBackToTheCategoryBaseClass:
    """Without a registry entry, the resolver finds the plugin's own config class."""

    @pytest.mark.parametrize("env_type,category", SHIPPED_ENVIRONMENTS)
    def test_shipped_environment_resolves_its_config_schema_class(
        self, env_type, category
    ):
        """Each shipped environment resolves to its config_schema class."""
        from panther.config.core.models.environment import ExecutionEnvironmentConfig
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        base = (
            NetworkEnvironmentConfig
            if category == "network_environment"
            else ExecutionEnvironmentConfig
        )
        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=None,
        ):
            result = PluginConfigResolver().resolve_environment_config_class(
                env_type, category
            )

        assert result is not None
        assert result.__module__ == (
            f"panther.plugins.environments.{category}.{env_type}.config_schema"
        )
        assert issubclass(result, base) and result is not base

    @pytest.mark.parametrize(
        "env_type,category",
        [
            ("no_such_env", "network_environment"),
            ("no_such_env", "execution_environment"),
            ("docker_compose", "no_such_category"),
        ],
    )
    def test_unknown_environment_or_category_resolves_to_none(self, env_type, category):
        """An unknown type or category finds no config class."""
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=None,
        ):
            result = PluginConfigResolver().resolve_environment_config_class(
                env_type, category
            )

        assert result is None


# Each implementation type a service may write, and the plugin type the
# registry is asked for.
SERVICE_TYPES = [
    ("iut", "iut"),
    ("IUT", "iut"),
    ("testers", "tester"),
    ("TESTERS", "tester"),
]

# Shipped environment plugins a service might name by mistake, the module that
# registers each, and how the plugin check names its type.
ENVIRONMENT_PLUGINS = [
    (
        "docker_compose",
        "panther.plugins.environments.network_environment.docker_compose."
        "docker_compose",
        "a network environment plugin",
    ),
    (
        "gdb",
        "panther.plugins.environments.execution_environment.gdb.gdb",
        "an execution environment plugin",
    ),
]


def _model_registered_as(plugin_type: str, model: type):
    """Return a stand-in for get_config_model that knows one plugin type.

    Args:
        plugin_type: The plugin type the stand-in has a model for.
        model: The model it returns for that type.

    Returns:
        A function answering get_config_model's arguments with ``model`` for
        ``plugin_type`` and with None for any other type, or for none.
    """

    def get_config_model(plugin_name, wanted_type=None):
        return model if wanted_type == plugin_type else None

    return get_config_model


def _assert_registered(name: str, module: str) -> None:
    """Import a plugin's module and check that the registry has its model.

    Without a model by that name, a lookup that finds none proves nothing.

    Args:
        name: The plugin's name.
        module: The module that registers it.
    """
    import importlib

    from panther.plugins.core.plugin_decorators import get_config_model

    importlib.import_module(module)
    assert get_config_model(name) is not None, name


class TestAServiceGetsOnlyAModelRegisteredUnderItsOwnType:
    """The service resolver asks the registry for the service's own plugin type."""

    @pytest.mark.parametrize("service_type,plugin_type", SERVICE_TYPES)
    def test_the_registry_is_asked_for_the_services_plugin_type(
        self, service_type, plugin_type
    ):
        """An IUT gets its IUT plugin's model, a tester its tester plugin's."""
        from panther.config.core.models.service import ServiceConfig
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        class OwnTypeConfig(ServiceConfig):
            pass

        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            side_effect=_model_registered_as(plugin_type, OwnTypeConfig),
        ) as lookup:
            result = PluginConfigResolver().resolve_service_config_class(
                service_type, "quic", "no_such_plugin_folder"
            )

        assert result is OwnTypeConfig
        lookup.assert_called_once_with("no_such_plugin_folder", plugin_type)

    @pytest.mark.parametrize("service_type", ["iut", "testers"])
    @pytest.mark.parametrize(
        "name,module", [(name, module) for name, module, _ in ENVIRONMENT_PLUGINS]
    )
    def test_a_service_naming_an_environment_plugin_gets_no_model(
        self, name, module, service_type
    ):
        """The environment plugin's own config model is not the service's."""
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        _assert_registered(name, module)

        result = PluginConfigResolver().resolve_service_config_class(
            service_type, "quic", name
        )

        assert result is None

    @pytest.mark.parametrize("service_type", ["tester", "service"])
    def test_the_registry_is_not_asked_for_any_other_type(self, service_type):
        """A misspelt type gets no model, whatever is registered by that name."""
        from panther.config.core.models.service import ServiceConfig
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=ServiceConfig,
        ) as lookup:
            result = PluginConfigResolver().resolve_service_config_class(
                service_type, "quic", "no_such_plugin_folder"
            )

        assert result is None
        lookup.assert_not_called()

    @pytest.mark.parametrize(
        "service_type", [None, 3, ["iut"]], ids=["none", "number", "list"]
    )
    def test_a_type_that_is_not_text_gets_no_model(self, service_type):
        """Python code that passes no text gets None, not an AttributeError."""
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        result = PluginConfigResolver().resolve_service_config_class(
            service_type, "quic", "picoquic"
        )

        assert result is None

    def test_an_implementation_type_member_is_text(self):
        """Control: a member of the enum is looked up as its value is."""
        from panther.config.core.models.service import ImplementationType, ServiceConfig
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            side_effect=_model_registered_as("tester", ServiceConfig),
        ):
            result = PluginConfigResolver().resolve_service_config_class(
                ImplementationType.TESTERS, "quic", "no_such_plugin_folder"
            )

        assert result is ServiceConfig

    def test_a_tester_written_as_an_enum_member_gets_its_tester_model(self):
        """A service built in code may give its type as an ImplementationType."""
        from panther.config.core.components.builders import ServiceBuilder
        from panther.config.core.models.service import ImplementationType, ServiceConfig
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        class TesterConfig(ServiceConfig):
            pass

        service = {
            "implementation": {
                "name": "no_such_plugin_folder",
                "type": ImplementationType.TESTERS,
            },
            "protocol": {"name": "quic", "role": "server"},
        }
        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            side_effect=_model_registered_as("tester", TesterConfig),
        ):
            with patch(
                "panther.plugins.core.plugin_config_resolver."
                "get_plugin_config_resolver",
                return_value=PluginConfigResolver(),
            ):
                built = ServiceBuilder().build(service, service_name="tester")

        assert type(built) is TesterConfig


# A service's type and protocol as someone may write them, for a shipped tester
# and a shipped IUT. The first spelling of each is its plugin folder's.
SPELLINGS = [
    ("panther_ivy", "testers", "quic"),
    ("panther_ivy", "TESTERS", "quic"),
    ("panther_ivy", "Testers", "QUIC"),
    ("picoquic", "iut", "quic"),
    ("picoquic", "IUT", "quic"),
    ("picoquic", "iut", "QUIC"),
    ("picoquic", "Iut", "Quic"),
]


class TestAnUnregisteredServicesModelDoesNotDependOnLetterCase:
    """With no plugin registered, any letter case finds the plugin's own model."""

    @pytest.fixture(autouse=True)
    def no_registered_plugin(self):
        """Empty the registry's answers, and start from a resolver with no cache."""
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            return_value=None,
        ):
            with patch(
                "panther.plugins.core.plugin_config_resolver."
                "get_plugin_config_resolver",
                return_value=PluginConfigResolver(),
            ):
                yield

    @staticmethod
    def _own_model(name):
        """Return the config class of the plugin ``name``."""
        if name == "panther_ivy":
            from panther.plugins.services.testers.panther_ivy import config_schema

            return config_schema.PantherIvyConfig
        from panther.plugins.services.iut.quic.picoquic import config_schema

        return config_schema.PicoquicConfig

    @pytest.mark.parametrize("name,service_type,protocol", SPELLINGS)
    def test_the_built_service_has_its_plugins_model_and_timeout(
        self, name, service_type, protocol
    ):
        """A tester written TESTERS waits as long as one written testers."""
        from panther.config.core.components.builders import ServiceBuilder

        model = self._own_model(name)
        service = {
            "implementation": {"name": name, "type": service_type},
            "protocol": {"name": protocol, "version": "rfc9000", "role": "server"},
        }

        built = ServiceBuilder().build(service, service_name="server")

        assert type(built) is model
        assert built.timeout == model.model_fields["timeout"].default

    def test_a_protocol_that_is_not_text_still_finds_no_model(self):
        """Control: only text has a letter case, and nothing is raised."""
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        resolver = PluginConfigResolver()

        for protocol in (None, 5, ["quic"]):
            assert (
                resolver.resolve_service_config_class("iut", protocol, "picoquic")
                is None
            )


def _experiment(server="picoquic", server_type="iut", **sections) -> dict:
    """Return a configuration of one test, ``refused``, of a server and a client.

    Args:
        server: The plugin the server names; the client names picoquic.
        server_type: The server's implementation type.
        **sections: Sections of the test to add, or to put in place of its
            docker_compose network environment.

    Returns:
        The configuration, as a YAML file of it reads.
    """
    return {
        "tests": [
            {
                "name": "refused",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": server, "type": server_type},
                        "protocol": {"name": "quic", "role": "server"},
                    },
                    "client": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "role": "client",
                            "target": "server",
                        },
                    },
                },
                **sections,
            }
        ]
    }


@pytest.mark.parametrize(
    "service_type,role", [("iut", "an IUT"), ("testers", "a tester")]
)
@pytest.mark.parametrize(
    "name,kind", [(name, kind) for name, _, kind in ENVIRONMENT_PLUGINS]
)
def test_a_service_naming_an_environment_plugin_is_refused_at_load(
    name, kind, service_type, role
):
    """Loading names the service, the plugin and the type it is registered as."""
    from panther.config.core.manager import ConfigurationManager
    from panther.core.exceptions.experiment_exceptions import ConfigurationError

    with pytest.raises(ConfigurationError) as refused:
        ConfigurationManager().load_experiment_config(_experiment(name, service_type))

    assert (
        f"Service 'refused/server' names '{name}' as {role} (implementation.type "
        f"'{service_type}'), but '{name}' is not an IUT or tester plugin (it is "
        f"registered as {kind}): name an IUT or tester plugin in "
        "implementation.name"
    ) in str(refused.value)


def _load_as_a_run_does(tmp_path, config: dict):
    """Load a configuration and check its plugins as ``panther run`` does.

    Args:
        tmp_path: The folder to write the YAML file in.
        config: The configuration.

    Returns:
        The loaded test, and what the start check says of its experiment.
    """
    import yaml

    from panther.config.core.manager import ConfigurationManager

    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    manager = ConfigurationManager()
    manager.discover_plugins()
    _, experiment = manager.load_full_config(str(path))
    [test] = experiment.tests
    return test, manager.plugin_discovery.validate_experiment_plugins(experiment)


def test_a_run_loads_a_service_naming_an_environment_plugin_and_its_start_check_refuses(
    tmp_path,
):
    """``panther run`` refuses the service in its start check only."""
    from panther.config.core.models.service import ServiceConfig

    test, checked = _load_as_a_run_does(tmp_path, _experiment("docker_compose"))

    assert type(test.services["server"]) is ServiceConfig
    assert checked == (
        False,
        [
            "Service 'refused/server' names 'docker_compose' as an IUT "
            "(implementation.type 'iut'), but 'docker_compose' is not an IUT or "
            "tester plugin (it is registered as a network environment plugin): "
            "name an IUT or tester plugin in implementation.name"
        ],
    )


# Shipped plugins a test might name as its network environment by mistake, the
# module that registers each, and how the plugin check names its type.
NOT_NETWORK_ENVIRONMENTS = [
    (
        "picoquic",
        "panther.plugins.services.iut.quic.picoquic.picoquic",
        "an IUT plugin",
    ),
    (
        "gdb",
        "panther.plugins.environments.execution_environment.gdb.gdb",
        "an execution environment plugin",
    ),
]


class TestAnEnvironmentGetsOnlyAModelRegisteredUnderItsOwnCategory:
    """Each of the three environment lookups asks for the environment's category."""

    @pytest.mark.parametrize(
        "name,module,category",
        [
            (name, module, "network_environment")
            for name, module, _ in NOT_NETWORK_ENVIRONMENTS
        ]
        + [
            (*NOT_NETWORK_ENVIRONMENTS[0][:2], "execution_environment"),
            (*ENVIRONMENT_PLUGINS[0][:2], "execution_environment"),
        ],
    )
    def test_the_resolver_gives_no_model_of_another_type(self, name, module, category):
        """A plugin registered under another type is not the environment's."""
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        _assert_registered(name, module)

        result = PluginConfigResolver().resolve_environment_config_class(name, category)

        assert result is None

    @pytest.mark.parametrize("category", [None, "", "iut", "no_such_category"])
    def test_the_resolver_gives_no_model_for_what_is_no_environment_category(
        self, category
    ):
        """Not even the model of a plugin registered under that very type."""
        from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

        _assert_registered(*NOT_NETWORK_ENVIRONMENTS[0][:2])

        result = PluginConfigResolver().resolve_environment_config_class(
            "picoquic", category
        )

        assert result is None

    @pytest.mark.parametrize(
        "name,module", [(name, module) for name, module, _ in NOT_NETWORK_ENVIRONMENTS]
    )
    def test_the_builder_adds_no_field_of_another_types_model(self, name, module):
        """The network environment stays as written, for the plugin check."""
        _assert_registered(name, module)
        builder = ExperimentBuilder()
        builder.reset_context()

        assert builder._build_network_environment({"type": name}) == {"type": name}

    def test_the_execution_environment_check_reads_the_network_environments_model(self):
        """A network environment that applies none refuses the test's strace."""
        from panther.config.core.models.experiment import TestConfig
        from panther.core.exceptions.fast_fail import ConfigurationException

        class AppliesNone(NetworkEnvironmentConfig):
            applies_execution_environments = False

        test = TestConfig(
            **{
                **_experiment()["tests"][0],
                "network_environment": {"type": "no_such_environment"},
                "execution_environment": [{"type": "strace"}],
            }
        )

        with patch(
            "panther.plugins.core.plugin_decorators.get_config_model",
            side_effect=_model_registered_as("network_environment", AppliesNone),
        ):
            with pytest.raises(
                ConfigurationException,
                match="the no_such_environment network environment cannot apply",
            ):
                ExperimentBuilder()._refuse_unappliable_execution_environments(test)


@pytest.mark.parametrize(
    "name,kind", [(name, kind) for name, _, kind in NOT_NETWORK_ENVIRONMENTS]
)
def test_a_network_environment_naming_another_plugin_is_refused_at_load(name, kind):
    """Loading names the test, the key, the plugin and the type it has."""
    from panther.config.core.manager import ConfigurationManager
    from panther.core.exceptions.experiment_exceptions import ConfigurationError

    with pytest.raises(ConfigurationError) as refused:
        ConfigurationManager().load_experiment_config(
            _experiment(network_environment={"type": name})
        )

    assert (
        f"Test 'refused' names '{name}' as its network environment "
        f"(network_environment.type), but '{name}' is not a network environment "
        f"plugin (it is registered as {kind}): name a network environment plugin "
        "in network_environment.type"
    ) in str(refused.value)


def test_a_run_loads_a_network_environment_naming_gdb_and_its_start_check_refuses(
    tmp_path,
):
    """The loaded environment has no field of gdb's, and the start check names it."""
    test, checked = _load_as_a_run_does(
        tmp_path, _experiment(network_environment={"type": "gdb"})
    )

    assert not hasattr(test.network_environment, "auto_backtrace")
    assert checked == (
        False,
        [
            "Test 'refused' names 'gdb' as its network environment "
            "(network_environment.type), but 'gdb' is not a network environment "
            "plugin (it is registered as an execution environment plugin): name a "
            "network environment plugin in network_environment.type"
        ],
    )


# Shipped plugins a test might list as an execution environment by mistake, and
# how the plugin check names their type.
NOT_EXECUTION_ENVIRONMENTS = [("picoquic", "an IUT plugin")] + [
    (name, "a network environment plugin")
    for name, category in SHIPPED_ENVIRONMENTS
    if category == "network_environment"
]

# The two ways to write an entry that is in use.
IN_USE = pytest.mark.parametrize(
    "in_use", [{}, {"enabled": True}], ids=["no_enabled_key", "enabled_true"]
)


def _execution_environment_refusal(name: str, kind: str) -> str:
    """Return the plugin check's message for an entry of the wrong type.

    Args:
        name: The plugin the entry names.
        kind: The type the plugin is registered as, in words.

    Returns:
        The message for test ``refused``.
    """
    return (
        f"Test 'refused' names '{name}' as an execution environment "
        f"(execution_environment.type), but '{name}' is not an execution "
        f"environment plugin (it is registered as {kind}): name an execution "
        "environment plugin in execution_environment.type"
    )


@IN_USE
@pytest.mark.parametrize("name,kind", NOT_EXECUTION_ENVIRONMENTS)
def test_an_execution_environment_naming_another_plugin_is_refused_at_load(
    name, kind, in_use
):
    """Loading names the test, the key, the plugin and the type it has."""
    from panther.config.core.manager import ConfigurationManager
    from panther.core.exceptions.experiment_exceptions import ConfigurationError

    with pytest.raises(ConfigurationError) as refused:
        ConfigurationManager().load_experiment_config(
            _experiment(execution_environment=[{"type": name, **in_use}])
        )

    assert _execution_environment_refusal(name, kind) in str(refused.value)


@IN_USE
@pytest.mark.parametrize("name,kind", NOT_EXECUTION_ENVIRONMENTS)
def test_a_run_refuses_an_execution_environment_naming_another_plugin_in_its_start_check(
    tmp_path, name, kind, in_use
):
    """``panther run`` loads the entry, and its start check names it."""
    _, checked = _load_as_a_run_does(
        tmp_path, _experiment(execution_environment=[{"type": name, **in_use}])
    )

    assert checked == (False, [_execution_environment_refusal(name, kind)])


@pytest.mark.parametrize("name", [name for name, _ in NOT_EXECUTION_ENVIRONMENTS])
def test_a_disabled_execution_environment_naming_another_plugin_is_left_out(
    tmp_path, name
):
    """An entry with ``enabled: false`` is dropped before the plugin check."""
    test, checked = _load_as_a_run_does(
        tmp_path,
        _experiment(
            execution_environment=[{"type": name, "enabled": False}, {"type": "strace"}]
        ),
    )

    assert [entry.type for entry in test.execution_environment] == ["strace"]
    assert checked == (True, [])


@IN_USE
def test_an_execution_environment_plugin_is_accepted(tmp_path, in_use):
    """Control: strace is of the section's own type."""
    test, checked = _load_as_a_run_does(
        tmp_path, _experiment(execution_environment=[{"type": "strace", **in_use}])
    )

    assert [entry.type for entry in test.execution_environment] == ["strace"]
    assert checked == (True, [])


@IN_USE
def test_a_misspelt_execution_environment_is_reported_as_missing(tmp_path, in_use):
    """Control: a name no plugin has gets the message for a missing plugin."""
    _, checked = _load_as_a_run_does(
        tmp_path, _experiment(execution_environment=[{"type": "strase", **in_use}])
    )

    assert checked == (
        False,
        ["Required execution environment plugin 'strase' not found"],
    )

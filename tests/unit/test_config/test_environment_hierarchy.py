"""Tests for unified environment config hierarchy."""

import re
from pathlib import Path

import panther.plugins.environments.execution_environment as execution_environment
from panther.config.core.models.environment import (
    EnvironmentConfig,
    ExecutionEnvironmentConfig,
    NetworkEnvironmentConfig,
)
from panther.config.core.models.experiment import ExperimentConfig


class TestNetworkEnvironmentHierarchy:
    """NetworkEnvironmentConfig is the base for all network env plugin configs."""

    def test_docker_compose_isinstance(self):
        from panther.plugins.environments.network_environment.docker_compose.config_schema import (
            DockerComposeConfig,
        )

        dc = DockerComposeConfig()
        assert isinstance(dc, NetworkEnvironmentConfig)
        assert isinstance(dc, EnvironmentConfig)

    def test_shadow_ns_isinstance(self):
        from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
            ShadowNSConfig,
        )

        sn = ShadowNSConfig()
        assert isinstance(sn, NetworkEnvironmentConfig)
        assert isinstance(sn, EnvironmentConfig)

    def test_localhost_isinstance(self):
        from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (
            LocalhostSingleContainerConfig,
        )

        lc = LocalhostSingleContainerConfig()
        assert isinstance(lc, NetworkEnvironmentConfig)
        assert isinstance(lc, EnvironmentConfig)

    def test_network_env_has_network_fields(self):
        """NetworkEnvironmentConfig should have network_name, subnet, enable_ipv6."""
        nec = NetworkEnvironmentConfig(type="test")
        assert nec.network_name is None
        assert nec.subnet is None
        assert nec.enable_ipv6 is False

    def test_docker_compose_inherits_monitoring_fields(self):
        """DockerComposeConfig should inherit monitoring fields, not duplicate them."""
        from panther.plugins.environments.network_environment.docker_compose.config_schema import (
            DockerComposeConfig,
        )

        dc = DockerComposeConfig()
        assert dc.enable_background_monitoring is True
        # DockerCompose overrides this default (10 vs base 5)
        assert dc.monitoring_interval_seconds == 10
        assert dc.failure_threshold_count == 1

    def test_docker_compose_no_plugin_config(self):
        """No plugin_config dict on environment configs."""
        from panther.plugins.environments.network_environment.docker_compose.config_schema import (
            DockerComposeConfig,
        )

        dc = DockerComposeConfig()
        assert (
            not hasattr(dc, "plugin_config") or "plugin_config" not in dc.model_fields
        )


class TestExecutionEnvironmentHierarchy:
    """ExecutionEnvironmentConfig is the base for all exec env plugin configs."""

    def test_gdb_isinstance(self):
        from panther.plugins.environments.execution_environment.gdb.config_schema import (
            GdbConfig,
        )

        gdb = GdbConfig()
        assert isinstance(gdb, ExecutionEnvironmentConfig)
        assert isinstance(gdb, EnvironmentConfig)

    def test_strace_isinstance(self):
        from panther.plugins.environments.execution_environment.strace.config_schema import (
            StraceConfig,
        )

        st = StraceConfig()
        assert isinstance(st, ExecutionEnvironmentConfig)
        assert isinstance(st, EnvironmentConfig)

    def test_exec_env_has_exec_fields(self):
        """ExecutionEnvironmentConfig should have output_format."""
        eec = ExecutionEnvironmentConfig(type="test")
        assert eec.output_format == "json"

    def test_strace_inherits_monitoring_and_overrides(self):
        """Strace overrides failure_threshold_count default to 3."""
        from panther.plugins.environments.execution_environment.strace.config_schema import (
            StraceConfig,
        )

        st = StraceConfig()
        assert st.enable_background_monitoring is True
        assert st.failure_threshold_count == 3  # strace override

    def test_exec_env_schema_says_only_the_last_wrapping_environment_runs(self):
        """The schema says which wrapper runs and lists every shipped type.

        The description is the text that ``panther config schema --format json``
        or ``--format yaml`` and model_json_schema() publish; the command's
        default text format omits it. Each phrase below is the docstring's
        statement of one behaviour, so a change to that behaviour updates its
        phrase here.
        """
        description = ExperimentConfig.model_json_schema()["$defs"][
            "ExecutionEnvironmentConfig"
        ]["description"]
        text = " ".join(description.split())
        for phrase in [
            "on each service only the last listed environment that wraps it runs",
            "``iterations`` wraps only when it runs more than once",
            "An environment's ``services`` list names the services it wraps, "
            "testers included; loading refuses a name that is not a service of "
            "the test.",
            "Without a list, ``iterations`` wraps every service and every other "
            "type wraps the IUTs only: it skips each service whose "
            "implementation type is ``testers``.",
            "An environment listed after ``iterations`` must wrap every service "
            "``iterations`` wraps.",
            "Loading checks this for an ``iterations`` that runs more than once, "
            "in a test with an IUT",
            "Setup logs an INFO line naming each service an environment does not "
            "select.",
            "``gdb`` skips a service whose implementation sets "
            "``debug_compatible`` to false",
            "``gperf_cpu`` and ``gperf_heap`` skip a service whose implementation "
            "sets ``gperf_compatible`` to false",
            "setup logs a WARNING naming each wrapper that is replaced",
            "When the program of the wrapper that runs is missing from the "
            "service's image, the container logs a WARNING naming it and the "
            "service runs with no wrapper: a replaced one does not come back.",
            "The missing wrapper's own time limit is dropped too.",
            "Behind such a limit, only a program written without shell characters "
            "is looked up: another one that is missing ends the run.",
            "Only the ``docker_compose`` network environment applies execution "
            "environments. Loading a configuration through ConfigurationManager "
            "(``panther run``, ``panther config validate``) refuses a "
            "``localhost_single_container`` or ``shadow_ns`` test that lists "
            "any, before any image is built, whether or not the listed "
            "environment's plugin could be created",
            "A test built without that check is refused later by the network "
            "environment, after the service images are built, for each listed "
            "environment that was created: a listed environment that fails to be "
            "created is dropped there with an ERROR or WARNING line.",
            "It is not set up and causes no refusal, but, when its plugin is "
            "known, it still counts among the environments that choose the "
            "runtime mode (minimal, debug or profile) of the images of the "
            "services it would wrap.",
        ]:
            assert phrase in text
        assert "can be stacked" not in text

        [types_paragraph] = [
            paragraph
            for paragraph in description.split("\n\n")
            if paragraph.startswith("Available types")
        ]
        listed = sorted(re.findall(r"``(\w+)``", types_paragraph))
        plugins = Path(execution_environment.__file__).parent
        shipped = sorted(
            path.parent.name for path in plugins.glob("*/config_schema.py")
        )
        assert listed == shipped

    def test_exec_env_services_field_says_an_empty_list_is_refused(self):
        """The services field's description states what an empty list does."""
        description = ExecutionEnvironmentConfig.model_fields["services"].description
        text = " ".join(description.split())
        assert "An empty list is refused" in text

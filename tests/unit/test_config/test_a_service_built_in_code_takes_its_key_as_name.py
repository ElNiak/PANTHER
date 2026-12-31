"""A service built in code, not through the config loader, takes its key as its name.

The loader copies each service's key into the service's ``name`` before it
builds the test; a test built directly from a dict gets the same name from
its ``services`` key, and a name already given is kept. ``ServiceConfig``
still declares no ``name`` field. A service manager reads the name, so a
manager built from such a service starts.
"""

from panther.config.core.models.experiment import ExperimentConfig, TestConfig
from panther.config.core.models.service import ServiceConfig
from panther.plugins.services.iut.quic.picoquic.picoquic import PicoquicServiceManager


def _service(role, **extra):
    """Return a picoquic service's data; a client targets the service "server"."""
    protocol = {"name": "quic", "version": "rfc9000", "role": role}
    if role == "client":
        protocol["target"] = "server"
    service = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": protocol,
    }
    service.update(extra)
    return service


def _test(services):
    """Return a one-test config's test data with these services."""
    return {
        "name": "handshake",
        "network_environment": {"type": "docker_compose"},
        "services": services,
    }


def _build_manager(service):
    """Build the manager with the arguments the plugin factory passes."""
    return PicoquicServiceManager(
        service_config_to_test=service,
        service_type=service.implementation.type,
        protocol=service.protocol,
        implementation_name=service.implementation.name,
        event_manager=None,
        emitter_registry=None,
        global_config=None,
        test_case=None,
    )


def test_each_service_of_a_test_built_from_a_dict_takes_its_key():
    """Every service of a test built from a dict is named after its key."""
    test = TestConfig(
        **_test({"server": _service("server"), "client": _service("client")})
    )

    assert {key: service.name for key, service in test.services.items()} == {
        "server": "server",
        "client": "client",
    }


def test_a_service_of_an_experiment_built_from_a_dict_takes_its_key():
    """A test inside an experiment built from a dict names its services too."""
    experiment = ExperimentConfig(tests=[_test({"server": _service("server")})])

    [test] = experiment.tests
    assert test.services["server"].name == "server"


def test_a_manager_built_from_a_dict_built_service_starts():
    """A service manager built from such a service starts and takes its name."""
    test = TestConfig(**_test({"server": _service("server")}))

    manager = _build_manager(test.services["server"])

    assert manager.service_name == "server"


def test_a_name_already_given_is_kept():
    """A service whose name is set keeps it; only a missing name is filled."""
    test = TestConfig(
        **_test(
            {
                "server": _service("server", name="primary"),
                "client": _service("client"),
            }
        )
    )

    assert test.services["server"].name == "primary"
    assert test.services["client"].name == "client"


def test_services_assigned_whole_take_their_keys():
    """Services assigned to a built test whole are named after their keys."""
    test = TestConfig(**_test({"server": _service("server")}))

    test.services = {"peer": ServiceConfig(**_service("server"))}

    assert test.services["peer"].name == "peer"


def test_service_config_still_declares_no_name_field():
    """The name stays an extra value: ServiceConfig's schema gains no field."""
    assert "implementation" in ServiceConfig.model_fields
    assert "name" not in ServiceConfig.model_fields
    assert "name" not in ServiceConfig.model_json_schema()["properties"]

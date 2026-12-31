"""Validating an experiment reports each plugin it names that does not exist.

``panther run`` refuses an experiment whose IUT, tester or environment plugin
cannot be found. The configuration manager runs the same check whenever it
validates an experiment, so ``panther config validate`` gives that verdict too.
"""

from panther.config.core.manager import ConfigurationManager


def experiment_with_server(implementation: str) -> dict:
    """Return a one-test experiment whose server names ``implementation``.

    Args:
        implementation: Name of the server's IUT plugin.

    Returns:
        A raw experiment configuration.
    """
    return {
        "tests": [
            {
                "name": "required plugins",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": implementation, "type": "iut"},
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
            }
        ]
    }


def plugin_errors(config: dict) -> list:
    """Validate ``config`` and return the messages of its plugin errors.

    Args:
        config: A raw experiment configuration.

    Returns:
        The message of every error the validation filed under ``plugins``.
    """
    result = ConfigurationManager().validate_experiment_config(config)
    return [error.message for error in result.errors if error.field == "plugins"]


def test_unknown_implementation_is_an_error():
    """A server naming a plugin that does not exist fails validation."""
    manager = ConfigurationManager()

    result = manager.validate_experiment_config(experiment_with_server("no_such_iut"))

    assert not result.is_valid
    assert [error.message for error in result.errors if error.field == "plugins"] == [
        "Required IUT implementation plugin 'no_such_iut' not found"
    ]


def test_existing_implementations_raise_no_plugin_error():
    """The same experiment naming picoquic twice has no plugin error."""
    assert plugin_errors(experiment_with_server("picoquic")) == []

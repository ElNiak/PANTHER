"""A placeholder naming a service the context does not declare logs a WARNING.

Each network resolver still resolves such a placeholder, with default service
info it adds to the context. When the context declares services, the resolver
logs a WARNING that names the placeholder's service and the declared ones,
since the name may be mistyped. An entry the resolver added by default is not a
declared service: it never makes an empty context look populated, and no later
WARNING lists it among the known services, in the same command or in a later
command that shares the context.
"""

import logging

import pytest

from panther.config.core.models.network_resolution import (
    NetworkResolutionContext,
    NetworkServiceInfo,
)
from panther.plugins.environments.network_environment.docker_compose.docker_network_resolver import (  # noqa: E501
    DockerComposeNetworkResolver,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_network_resolver import (  # noqa: E501
    LocalhostNetworkResolver,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_network_resolver import (  # noqa: E501
    ShadowNetworkResolver,
)

RESOLVERS = {
    "docker_compose": DockerComposeNetworkResolver,
    "localhost_single_container": LocalhostNetworkResolver,
    "shadow_ns": ShadowNetworkResolver,
}

DECLARED = "known services ['server', 'client'];"


def context_of(resolver, *service_names):
    """Return a context declaring the named services, populated by the resolver."""
    context = NetworkResolutionContext(environment_type="test")
    for name in service_names:
        context.add_service(NetworkServiceInfo(service_name=name))
    resolver.populate_service_network_info(context)
    return context


@pytest.fixture
def warnings_of(caplog, monkeypatch):
    """Capture a resolver's logger from WARNING up, with pytest's caplog.

    A logger PANTHER's LoggerFactory has configured does not propagate, so
    the resolver's logger is made to propagate to caplog's handler while the
    test runs. Returns a function that takes a resolver and returns a
    function giving the messages its logger has logged so far; each record
    must be a WARNING, not an ERROR.
    """

    def attach(resolver):
        monkeypatch.setattr(resolver.logger, "propagate", True)
        caplog.set_level(logging.WARNING, logger=resolver.logger.name)

        def messages():
            records = [
                record
                for record in caplog.records
                if record.name == resolver.logger.name
                and record.levelno >= logging.WARNING
            ]
            assert [record.levelno for record in records] == [logging.WARNING] * len(
                records
            )
            return [record.getMessage() for record in records]

        return messages

    return attach


def a_typo_is_captured(resolver, messages):
    """Say whether a typo in a populated context adds one captured message."""
    before = len(messages())
    resolver.resolve_network_placeholders(
        "run @{sevrer:hostname}", context_of(resolver, "server", "client")
    )
    return len(messages()) == before + 1


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_a_mistyped_service_logs_the_known_services(env, warnings_of):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)
    context = context_of(resolver, "server", "client")

    results = resolver.resolve_network_placeholders(
        "run --addr=@{sevrer:hostname}", context
    )

    assert len(results) == 1
    assert "sevrer" in context.list_service_names()
    assert len(messages()) == 1
    assert "'sevrer'" in messages()[0]
    assert DECLARED in messages()[0]


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_an_unknown_service_in_an_empty_context_logs_no_warning(env, warnings_of):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)

    resolver.resolve_network_placeholders(
        "run --addr=@{server:hostname}", context_of(resolver)
    )

    assert messages() == []
    assert a_typo_is_captured(resolver, messages)


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_two_unknown_services_in_an_empty_context_log_no_warning(env, warnings_of):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)
    context = context_of(resolver)

    results = resolver.resolve_network_placeholders(
        "run @{sevrer:hostname} @{clinet:hostname}", context
    )

    assert len(results) == 2
    assert context.list_service_names() == ["sevrer", "clinet"]
    assert messages() == []
    assert a_typo_is_captured(resolver, messages)


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_a_second_typo_in_a_command_lists_only_the_declared_services(env, warnings_of):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)

    resolver.resolve_network_placeholders(
        "run @{sevrer:hostname} @{clinet:hostname}",
        context_of(resolver, "server", "client"),
    )

    assert len(messages()) == 2
    assert "'sevrer'" in messages()[0]
    assert "'clinet'" in messages()[1]
    assert all(DECLARED in message for message in messages())


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_a_typo_from_an_earlier_command_is_not_listed_in_a_later_warning(
    env, warnings_of
):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)
    context = context_of(resolver, "server", "client")

    resolver.resolve_network_placeholders("run @{sevrer:hostname}", context)
    resolver.resolve_network_placeholders("run @{clinet:hostname}", context)

    assert len(messages()) == 2
    assert "'clinet'" in messages()[1]
    assert DECLARED in messages()[1]


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_a_known_service_logs_no_warning(env, warnings_of):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)

    resolver.resolve_network_placeholders(
        "run --addr=@{server:hostname}", context_of(resolver, "server")
    )

    assert messages() == []
    assert a_typo_is_captured(resolver, messages)

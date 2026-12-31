"""A default service info stays a default with its context, whoever reads it.

A network resolver that meets a placeholder naming a service its context does
not declare adds default service info for it. The context records that entry
as a default, so it never makes an empty context look populated and no later
WARNING lists it among the known services: whichever resolver reads the
context next, and after the context is copied with ``copy.deepcopy``,
``model_copy(deep=True)`` or a pickle round trip. The record does not stop a
resolver from being pickled. A service added with ``add_service`` is declared,
even when it replaces a default of the same name.
"""

import copy
import io
import logging
import pickle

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

#: The ways a context is copied, each with the function that copies it.
COPIES = [
    ("deepcopy", copy.deepcopy),
    ("model_copy", lambda context: context.model_copy(deep=True)),
    ("pickle", lambda context: pickle.loads(pickle.dumps(context))),
]


def context_of(resolver, *service_names):
    """Return a context declaring the named services, populated by the resolver."""
    context = NetworkResolutionContext(environment_type="test")
    for name in service_names:
        context.add_service(NetworkServiceInfo(service_name=name))
    resolver.populate_service_network_info(context)
    return context


class LoggerByNamePickler(pickle.Pickler):
    """Pickle each logger as its name.

    Once LoggerFactory has replaced logging.getLogger, which PANTHER's
    loggers do on first use, no logger pickles; carrying loggers by name keeps
    that out of a test of what else a resolver holds.
    """

    def persistent_id(self, obj):
        """Name a logger; pickle anything else as usual."""
        if isinstance(obj, logging.Logger):
            return ("logger", obj.name)
        return None


class LoggerByNameUnpickler(pickle.Unpickler):
    """Unpickle a logger LoggerByNamePickler named."""

    def persistent_load(self, pid):
        """Return the logger of that name."""
        kind, name = pid
        assert kind == "logger"
        return logging.getLogger(name)


def pickle_round_trip(obj):
    """Return a copy of obj made by pickling it, with loggers carried by name."""
    buffer = io.BytesIO()
    LoggerByNamePickler(buffer).dump(obj)
    buffer.seek(0)
    return LoggerByNameUnpickler(buffer).load()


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


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_a_default_made_by_one_resolver_does_not_populate_the_context(
    env, caplog, warnings_of
):
    first, second = RESOLVERS[env](), RESOLVERS[env]()
    messages = warnings_of(second)
    context = context_of(first)

    first.resolve_network_placeholders("run @{x:hostname}", context)
    caplog.clear()
    second.resolve_network_placeholders("run @{y:hostname}", context)

    assert context.list_service_names() == ["x", "y"]
    assert messages() == []
    # The same capture does see a typo in a populated context.
    second.resolve_network_placeholders(
        "run @{sevrer:hostname}", context_of(second, "server", "client")
    )
    assert len(messages()) == 1
    assert DECLARED in messages()[0]


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_a_default_made_by_one_resolver_is_not_listed_by_another(
    env, caplog, warnings_of
):
    first, second = RESOLVERS[env](), RESOLVERS[env]()
    messages = warnings_of(second)
    context = context_of(first, "server", "client")

    first.resolve_network_placeholders("run @{sevrer:hostname}", context)
    caplog.clear()
    second.resolve_network_placeholders("run @{clinet:hostname}", context)

    assert len(messages()) == 1
    assert "'clinet'" in messages()[0]
    assert DECLARED in messages()[0]
    assert "sevrer" not in messages()[0]


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_a_resolver_that_made_a_default_still_pickles(env, caplog, warnings_of):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)
    context = context_of(resolver, "server", "client")

    resolver.resolve_network_placeholders("run @{sevrer:hostname}", context)
    restored = pickle_round_trip(resolver)
    caplog.clear()
    restored.resolve_network_placeholders("run @{clinet:hostname}", context)

    assert type(restored) is type(resolver)
    assert len(messages()) == 1
    assert DECLARED in messages()[0]


@pytest.mark.parametrize("env", sorted(RESOLVERS))
@pytest.mark.parametrize(
    "copier", [copier for _, copier in COPIES], ids=[name for name, _ in COPIES]
)
def test_a_copied_context_keeps_its_defaults(env, copier, caplog, warnings_of):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)
    context = context_of(resolver, "server", "client")

    resolver.resolve_network_placeholders("run @{sevrer:hostname}", context)
    copied = copier(context)
    caplog.clear()
    resolver.resolve_network_placeholders("run @{clinet:hostname}", copied)

    assert copied.list_service_names() == ["server", "client", "sevrer", "clinet"]
    assert len(messages()) == 1
    assert "'clinet'" in messages()[0]
    assert DECLARED in messages()[0]


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_adding_a_service_named_like_a_default_declares_it(env, caplog, warnings_of):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)
    context = context_of(resolver, "server", "client")

    resolver.resolve_network_placeholders("run @{sevrer:hostname}", context)
    context.add_service(NetworkServiceInfo(service_name="sevrer"))
    caplog.clear()
    resolver.resolve_network_placeholders("run @{clinet:hostname}", context)

    assert len(messages()) == 1
    assert "known services ['server', 'client', 'sevrer'];" in messages()[0]


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_a_name_declared_in_one_context_stays_a_default_in_another(
    env, caplog, warnings_of
):
    resolver = RESOLVERS[env]()
    messages = warnings_of(resolver)
    with_default = context_of(resolver, "server")
    with_declared = context_of(resolver, "server")

    resolver.resolve_network_placeholders("run @{x:hostname}", with_default)
    with_declared.add_service(NetworkServiceInfo(service_name="x"))
    caplog.clear()
    resolver.resolve_network_placeholders("run @{y:hostname}", with_default)

    assert len(messages()) == 1
    assert "known services ['server'];" in messages()[0]

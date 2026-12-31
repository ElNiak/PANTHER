"""Each network resolver refuses, by name, a placeholder it cannot resolve.

Before it resolves a command, a resolver checks every placeholder against its
capability dictionary: an IP placeholder needs runtime or static IP resolution
and an explicit ``<format>_ip_format`` key, and any other attribute needs an
explicit ``<attribute>_resolution`` key. A missing key means unsupported. A
refused placeholder raises ``PlaceholderValidationException`` naming it, and
nothing in the command is resolved. The exception's expected format names the
resolver's IP formats only for a refused IP placeholder that another format
would resolve; it is empty for any other refusal, including an IP placeholder
refused because the resolver has neither runtime nor static IP resolution.

A placeholder naming a secondary endpoint (``@{service:ip[name]}``) needs an
explicit ``secondary_endpoint_resolution`` key, which only Docker Compose sets
true; the others refuse it on every attribute, with an empty expected format,
and so does a resolver whose dictionary has no such key. A secondary endpoint
carries only an IP, so Docker Compose refuses one on any other attribute. Each
refused placeholder gets exactly one message. A resolver without that key set
true refuses a secondary endpoint in the resolution step too, with the same
message, so one that skips the check of the command still refuses it.

A network environment that meets a refusal logs it at WARNING and keeps that
command unresolved; its other commands still resolve. Docker Compose,
Localhost and Shadow are each pinned, Shadow both for a list of commands and
for the phases a service's finalize_commands returns.
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.network_resolution import (
    NetworkAttribute,
    NetworkFormat,
    NetworkResolutionContext,
    NetworkServiceInfo,
)
from panther.core.exceptions import (
    EnvironmentResolutionException,
    PlaceholderValidationException,
)
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.docker_network_resolver import (
    DockerComposeNetworkResolver,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_network_resolver import (
    LocalhostNetworkResolver,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_network_resolver import (
    ShadowNetworkResolver,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)

RESOLVERS = {
    "docker_compose": DockerComposeNetworkResolver,
    "localhost_single_container": LocalhostNetworkResolver,
    "shadow_ns": ShadowNetworkResolver,
}

#: The IP formats each resolver refuses; every other format is supported.
REFUSED_IP_FORMATS = {
    "docker_compose": {"integer", "hostname"},
    "localhost_single_container": {"hex"},
    "shadow_ns": {"hex"},
}

#: The value each resolver gives the server's IP in each format it supports.
RESOLVED_IP = {
    ("docker_compose", "decimal"): "$(resolve_hostname server decimal)",
    ("docker_compose", "dotted"): "$(resolve_hostname server dotted)",
    ("docker_compose", "hex"): "$(resolve_hostname server hex)",
    ("docker_compose", "string"): "$(resolve_hostname server dotted)",
    ("localhost_single_container", "decimal"): "2130706433",
    ("localhost_single_container", "dotted"): "127.0.0.1",
    ("localhost_single_container", "hostname"): "127.0.0.1",
    ("localhost_single_container", "string"): "127.0.0.1",
    ("localhost_single_container", "integer"): "2130706433",
    ("shadow_ns", "decimal"): "184549377",
    ("shadow_ns", "dotted"): "11.0.0.1",
    ("shadow_ns", "hostname"): "11.0.0.1",
    ("shadow_ns", "string"): "11.0.0.1",
    ("shadow_ns", "integer"): "184549377",
}

#: The resolvers that resolve a placeholder naming a secondary endpoint.
RESOLVES_A_SECONDARY_ENDPOINT = ["docker_compose"]


def _secondary_endpoint_key(env):
    """Return the resolver's secondary_endpoint_resolution key; None if it has none."""
    capabilities = RESOLVERS[env]().get_resolution_capabilities()
    return capabilities.get("secondary_endpoint_resolution")


#: The resolvers whose capabilities say they resolve no secondary endpoint.
NO_SECONDARY_ENDPOINT = [
    env for env in sorted(RESOLVERS) if _secondary_endpoint_key(env) is False
]

SUPPORTED = [
    (env, fmt.value)
    for env in RESOLVERS
    for fmt in NetworkFormat
    if fmt.value not in REFUSED_IP_FORMATS[env]
]
REFUSED = [
    (env, fmt) for env, formats in REFUSED_IP_FORMATS.items() for fmt in sorted(formats)
]


def _context(resolver, *service_names):
    """Return a context holding the named services, populated by the resolver."""
    context = NetworkResolutionContext(environment_type="test")
    for name in service_names:
        context.add_service(NetworkServiceInfo(service_name=name))
    resolver.populate_service_network_info(context)
    return context


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_every_format_and_non_ip_attribute_has_an_explicit_key(env):
    capabilities = RESOLVERS[env]().get_resolution_capabilities()

    expected = (
        {f"{fmt.value}_ip_format" for fmt in NetworkFormat}
        | {
            f"{attr.value}_resolution"
            for attr in NetworkAttribute
            if attr is not NetworkAttribute.IP
        }
        | {"secondary_endpoint_resolution"}
    )

    assert sorted(expected - capabilities.keys()) == []
    assert all(isinstance(capabilities[key], bool) for key in expected)
    refused = {
        key[: -len("_ip_format")]
        for key in expected
        if key.endswith("_ip_format") and capabilities[key] is False
    }
    assert refused == REFUSED_IP_FORMATS[env]
    assert capabilities["secondary_endpoint_resolution"] is (
        env in RESOLVES_A_SECONDARY_ENDPOINT
    )


@pytest.mark.parametrize("env,fmt", SUPPORTED)
def test_a_supported_ip_format_resolves(env, fmt):
    raw = f"@{{server:ip:{fmt}}}"
    resolver = RESOLVERS[env]()

    results = resolver.resolve_network_placeholders(
        f"run --addr={raw}", _context(resolver, "server")
    )

    assert [result.original_placeholder for result in results] == [raw]
    assert [result.resolved_value for result in results] == [RESOLVED_IP[env, fmt]]


def test_every_supported_format_has_its_resolved_value():
    assert sorted(RESOLVED_IP) == sorted(SUPPORTED)


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_an_ip_placeholder_without_a_format_resolves(env):
    resolver = RESOLVERS[env]()

    results = resolver.resolve_network_placeholders(
        "run --addr=@{server:ip}", _context(resolver, "server")
    )

    assert [result.original_placeholder for result in results] == ["@{server:ip}"]


@pytest.mark.parametrize("env,fmt", REFUSED)
def test_an_unsupported_ip_format_is_refused_by_name(env, fmt):
    raw = f"@{{server:ip:{fmt}}}"
    resolver = RESOLVERS[env]()

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            f"run --addr={raw}", _context(resolver, "server")
        )

    assert not isinstance(exc_info.value, EnvironmentResolutionException)
    assert exc_info.value.context["resolution_context"]["placeholder"] == raw
    assert f"{env} cannot resolve the {fmt} IP format for {raw}" in str(exc_info.value)
    assert exc_info.value.context["resolution_context"]["expected_format"] == (
        ", ".join(
            supported.value
            for supported in NetworkFormat
            if supported.value not in REFUSED_IP_FORMATS[env]
        )
    )


def test_a_refusal_comes_before_any_placeholder_is_resolved():
    resolver = LocalhostNetworkResolver()
    context = _context(resolver)

    with pytest.raises(PlaceholderValidationException):
        resolver.resolve_network_placeholders(
            "run @{server:port} --addr=@{client:ip:hex}", context
        )

    assert context.list_service_names() == []


class _ShadowWithoutStaticIps(ShadowNetworkResolver):
    """A Shadow resolver that says it cannot assign IPs statically."""

    def get_resolution_capabilities(self):
        capabilities = super().get_resolution_capabilities()
        capabilities["static_ip_resolution"] = False
        return capabilities


class _ShadowWithoutPortKey(ShadowNetworkResolver):
    """A Shadow resolver whose dictionary has no port_resolution key."""

    def get_resolution_capabilities(self):
        capabilities = super().get_resolution_capabilities()
        del capabilities["port_resolution"]
        return capabilities


def test_an_ip_needs_runtime_or_static_resolution():
    resolver = _ShadowWithoutStaticIps()

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            "run --addr=@{server:ip:dotted}", _context(resolver, "server")
        )

    assert "shadow_ns cannot resolve an IP for @{server:ip:dotted}" in str(
        exc_info.value
    )
    assert exc_info.value.context["resolution_context"]["expected_format"] == ""


def test_without_static_ips_a_non_ip_placeholder_still_resolves():
    resolver = _ShadowWithoutStaticIps()

    results = resolver.resolve_network_placeholders(
        "run --port=@{server:port}", _context(resolver, "server")
    )

    assert [result.resolved_value for result in results] == ["4433"]


def test_a_missing_capability_key_means_unsupported():
    resolver = _ShadowWithoutPortKey()

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            "run --port=@{server:port}", _context(resolver, "server")
        )

    assert "shadow_ns cannot resolve port for @{server:port}" in str(exc_info.value)


def test_a_refused_non_ip_placeholder_names_no_ip_format():
    resolver = _ShadowWithoutPortKey()

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            "run --port=@{server:port}", _context(resolver, "server")
        )

    assert exc_info.value.context["resolution_context"]["expected_format"] == ""


#: Every resolver with every attribute other than ip.
NON_IP_SECONDARY = [
    (env, attr.value)
    for env in sorted(RESOLVERS)
    for attr in NetworkAttribute
    if attr is not NetworkAttribute.IP
]


def _context_declaring_bgp_c(resolver):
    """Return a context whose server declares one secondary endpoint, bgp_c."""
    context = NetworkResolutionContext(environment_type="test")
    context.add_service(
        NetworkServiceInfo(
            service_name="server", secondary_endpoints={"bgp_c": "10.0.0.2"}
        )
    )
    resolver.populate_service_network_info(context)
    return context


def test_every_resolver_says_whether_it_resolves_a_secondary_endpoint():
    """Each resolver's own key puts it in exactly one of the two lists."""
    assert sorted(RESOLVES_A_SECONDARY_ENDPOINT + NO_SECONDARY_ENDPOINT) == sorted(
        RESOLVERS
    )


@pytest.mark.parametrize("env,attribute", NON_IP_SECONDARY)
def test_a_secondary_endpoint_on_a_non_ip_attribute_is_refused_by_name(env, attribute):
    raw = f"@{{server:{attribute}[bgp_c]}}"
    resolver = RESOLVERS[env]()

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            f"run --x={raw}", _context_declaring_bgp_c(resolver)
        )

    if env in RESOLVES_A_SECONDARY_ENDPOINT:
        expected = (
            f"{env} takes a secondary endpoint only on ip, not {attribute}, for {raw}"
        )
    else:
        expected = f"{env} cannot resolve a secondary endpoint for {raw}"
    assert str(exc_info.value).endswith(f": {expected}")
    assert exc_info.value.context["resolution_context"]["placeholder"] == raw
    assert exc_info.value.context["resolution_context"]["expected_format"] == ""


@pytest.mark.parametrize("env", NO_SECONDARY_ENDPOINT)
@pytest.mark.parametrize("fmt", ["dotted", "hex"])
def test_a_secondary_ip_is_refused_where_no_secondary_endpoint_resolves(env, fmt):
    raw = f"@{{server:ip[bgp_c]:{fmt}}}"
    resolver = RESOLVERS[env]()

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            f"run --addr={raw}", _context_declaring_bgp_c(resolver)
        )

    message = f"{env} cannot resolve a secondary endpoint for {raw}"
    assert resolver.validate_resolution_support(
        resolver.parser.parse_placeholders(raw)
    ) == [message]
    assert str(exc_info.value).endswith(f": {message}")
    assert exc_info.value.context["resolution_context"]["placeholder"] == raw
    assert exc_info.value.context["resolution_context"]["expected_format"] == ""


class _ComposeWithoutPortKey(DockerComposeNetworkResolver):
    """A Docker Compose resolver whose dictionary has no port_resolution key."""

    def get_resolution_capabilities(self):
        capabilities = super().get_resolution_capabilities()
        del capabilities["port_resolution"]
        return capabilities


@pytest.mark.parametrize(
    "resolver_class,message",
    [
        (
            _ComposeWithoutPortKey,
            "docker_compose takes a secondary endpoint only on ip, not port, "
            "for @{server:port[bgp_c]}",
        ),
        (
            _ShadowWithoutPortKey,
            "shadow_ns cannot resolve a secondary endpoint for @{server:port[bgp_c]}",
        ),
    ],
    ids=["docker_compose", "shadow_ns"],
)
def test_a_refused_secondary_endpoint_gets_that_message_alone(resolver_class, message):
    resolver = resolver_class()
    raw = "@{server:port[bgp_c]}"

    errors = resolver.validate_resolution_support(
        resolver.parser.parse_placeholders(raw)
    )

    assert errors == [message]
    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            f"run --port={raw}", _context_declaring_bgp_c(resolver)
        )
    assert str(exc_info.value).endswith(f": {message}")
    assert "; " not in str(exc_info.value)


class _ComposeWithoutSecondaryKey(DockerComposeNetworkResolver):
    """A Docker Compose resolver with no secondary_endpoint_resolution key."""

    def get_resolution_capabilities(self):
        capabilities = super().get_resolution_capabilities()
        capabilities.pop("secondary_endpoint_resolution", None)
        return capabilities


class _LocalhostWithoutSecondaryKey(LocalhostNetworkResolver):
    """A Localhost resolver with no secondary_endpoint_resolution key."""

    def get_resolution_capabilities(self):
        capabilities = super().get_resolution_capabilities()
        capabilities.pop("secondary_endpoint_resolution", None)
        return capabilities


@pytest.mark.parametrize(
    "resolver_class,env",
    [
        (_ComposeWithoutSecondaryKey, "docker_compose"),
        (_LocalhostWithoutSecondaryKey, "localhost_single_container"),
    ],
    ids=["docker_compose", "localhost_single_container"],
)
def test_a_resolver_without_the_secondary_endpoint_key_refuses_one(resolver_class, env):
    raw = "@{server:ip[bgp_c]:dotted}"
    resolver = resolver_class()

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            f"run --addr={raw}", _context_declaring_bgp_c(resolver)
        )

    message = f"{env} cannot resolve a secondary endpoint for {raw}"
    assert resolver.validate_resolution_support(
        resolver.parser.parse_placeholders(raw)
    ) == [message]
    assert str(exc_info.value).endswith(f": {message}")
    assert exc_info.value.context["resolution_context"]["placeholder"] == raw
    assert exc_info.value.context["resolution_context"]["expected_format"] == ""


def test_docker_compose_resolves_a_secondary_ip_to_the_declared_address():
    resolver = DockerComposeNetworkResolver()

    results = resolver.resolve_network_placeholders(
        "run --addr=@{server:ip[bgp_c]:dotted}", _context_declaring_bgp_c(resolver)
    )

    assert [result.resolved_value for result in results] == ["10.0.0.2"]


def test_docker_compose_still_refuses_an_unsupported_format_on_a_secondary_ip():
    raw = "@{server:ip[bgp_c]:integer}"
    resolver = DockerComposeNetworkResolver()

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(
            f"run --addr={raw}", _context_declaring_bgp_c(resolver)
        )

    assert f"docker_compose cannot resolve the integer IP format for {raw}" in str(
        exc_info.value
    )
    assert exc_info.value.context["resolution_context"]["expected_format"] == (
        ", ".join(
            supported.value
            for supported in NetworkFormat
            if supported.value not in REFUSED_IP_FORMATS["docker_compose"]
        )
    )


def _without_the_check(resolver_class):
    """Return a resolver whose resolve_network_placeholders checks nothing first.

    It overrides the method that calls validate_resolution_support and hands
    each placeholder straight to the resolution step.
    """

    class _ResolvesWithoutChecking(resolver_class):
        def resolve_network_placeholders(self, command_template, context):
            return [
                self._resolve_single_placeholder(placeholder, context)
                for placeholder in self.parser.parse_placeholders(command_template)
            ]

    return _ResolvesWithoutChecking()


#: Every resolver without the secondary endpoint capability, its key false or absent.
LACKS_THE_CAPABILITY = [
    *(pytest.param(RESOLVERS[env], env, id=env) for env in NO_SECONDARY_ENDPOINT),
    pytest.param(
        _ComposeWithoutSecondaryKey, "docker_compose", id="docker_compose-no-key"
    ),
    pytest.param(
        _LocalhostWithoutSecondaryKey,
        "localhost_single_container",
        id="localhost_single_container-no-key",
    ),
]


@pytest.mark.parametrize("resolver_class,env", LACKS_THE_CAPABILITY)
@pytest.mark.parametrize("target", ["ip[bgp_c]:dotted", "port[bgp_c]"])
def test_the_resolution_step_itself_refuses_a_secondary_endpoint(
    resolver_class, env, target
):
    """The refusal is the validator's, and comes before any service info is made."""
    raw = f"@{{server:{target}}}"
    resolver = _without_the_check(resolver_class)
    context = NetworkResolutionContext(environment_type="test")

    with pytest.raises(PlaceholderValidationException) as exc_info:
        resolver.resolve_network_placeholders(f"run --x={raw}", context)

    with pytest.raises(PlaceholderValidationException) as checked:
        resolver_class().resolve_network_placeholders(f"run --x={raw}", context)
    assert str(exc_info.value) == str(checked.value)
    assert str(exc_info.value).endswith(
        f": {env} cannot resolve a secondary endpoint for {raw}"
    )
    assert exc_info.value.context["resolution_context"] == (
        checked.value.context["resolution_context"]
    )
    assert context.list_service_names() == []


def test_the_resolution_step_still_resolves_a_secondary_ip_under_docker_compose():
    resolver = _without_the_check(DockerComposeNetworkResolver)

    results = resolver.resolve_network_placeholders(
        "run --addr=@{server:ip[bgp_c]:dotted}", _context_declaring_bgp_c(resolver)
    )

    assert [result.resolved_value for result in results] == ["10.0.0.2"]


@pytest.mark.parametrize("env", sorted(RESOLVERS))
def test_the_resolution_step_still_resolves_a_primary_ip(env):
    resolver = _without_the_check(RESOLVERS[env])

    results = resolver.resolve_network_placeholders(
        "run --addr=@{server:ip:dotted}", _context_declaring_bgp_c(resolver)
    )

    assert [result.resolved_value for result in results] == [RESOLVED_IP[env, "dotted"]]


def test_the_resolution_step_repeats_no_other_check_of_the_validator():
    """An attribute without a key is refused by the validator alone."""
    raw = "@{server:port}"
    resolver = _without_the_check(_ShadowWithoutPortKey)

    results = resolver.resolve_network_placeholders(
        f"run --port={raw}", _context_declaring_bgp_c(resolver)
    )

    assert resolver.validate_resolution_support(
        resolver.parser.parse_placeholders(raw)
    ) == [f"shadow_ns cannot resolve port for {raw}"]
    assert [result.resolved_value for result in results] == ["4433"]


class _WarningRecords(logging.Handler):
    """Collect the records of one logger from WARNING up.

    An environment's logger comes from LoggerFactory, which turns its
    propagation off, so the handler pytest's caplog puts on the root logger
    does not see it. A test can force propagation on, as
    test_a_placeholder_for_an_unknown_service_warns.py and
    test_a_default_service_info_follows_its_context.py do for a resolver's
    logger, or attach caplog.handler to the logger itself. This file
    attaches a handler of its own to the logger.
    """

    def __init__(self):
        super().__init__(logging.WARNING)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def shadow_environment(tmp_path):
    """A Shadow environment with its own EventManager and a WARNING collector.

    Yields the environment and the list of records the collector fills;
    template rendering is replaced, since only command resolution is under
    test.
    """
    EventManager.reset_instance()
    env = ShadowNsEnvironment(
        ShadowNSConfig(),
        str(tmp_path),
        "network_environment",
        "shadow_ns",
        EventManager(),
    )
    env.initialize(
        SimpleNamespace(name="refused placeholder"),
        str(tmp_path),
        EventManager(),
        None,
    )
    handler = _WarningRecords()
    level = env.logger.level
    env.logger.setLevel(logging.WARNING)
    env.logger.addHandler(handler)
    try:
        with patch.object(env, "generate_from_template"):
            yield env, handler.records
    finally:
        env.logger.removeHandler(handler)
        env.logger.setLevel(level)
        EventManager.reset_instance()


def test_an_environment_logs_a_refusal_and_keeps_that_command_unresolved(
    shadow_environment,
):
    env, records = shadow_environment
    refused = "run --addr=@{server:ip:hex}"
    service = SimpleNamespace(
        service_name="server",
        role="server",
        run_cmd=[refused, "run --addr=@{server:ip:dotted}"],
    )
    env.update_environment(
        execution_environment=[],
        global_config=None,
        plugin_manager=MagicMock(),
        services_managers=[service],
        test_config=SimpleNamespace(name="refused placeholder"),
    )

    env.generate_environment_services({}, "run_timestamp")

    assert service.run_cmd == [refused, "run --addr=11.0.0.1"]
    assert [record.levelno for record in records] == [logging.WARNING]
    message = records[0].getMessage()
    assert message.startswith(
        f"Failed to resolve placeholders in command '{refused}': "
    )
    assert "shadow_ns cannot resolve the hex IP format for @{server:ip:hex}" in message


def test_shadow_keeps_a_refused_command_of_a_finalized_phase_unresolved(
    shadow_environment,
):
    env, records = shadow_environment
    refused = "run --addr=@{server:ip:hex}"
    service = SimpleNamespace(
        service_name="server",
        role="server",
        finalize_commands=lambda: {
            "pre": [refused],
            "main": ["run --addr=@{server:ip:dotted}"],
        },
    )
    env.update_environment(
        execution_environment=[],
        global_config=None,
        plugin_manager=MagicMock(),
        services_managers=[service],
        test_config=SimpleNamespace(name="refused placeholder"),
    )

    env.generate_environment_services({}, "run_timestamp")

    assert service.run_cmd == {"pre": [refused], "main": ["run --addr=11.0.0.1"]}
    assert [record.levelno for record in records] == [logging.WARNING]
    message = records[0].getMessage()
    assert message.startswith(
        f"Failed to resolve placeholders in command '{refused}': "
    )
    assert "shadow_ns cannot resolve the hex IP format for @{server:ip:hex}" in message


@pytest.fixture
def compose_environment(tmp_path):
    """A Docker Compose environment with its own EventManager and a WARNING collector.

    Yields the environment, the list of records the collector fills, and a
    function that generates one service's entrypoint and returns the commands
    handed to its template; template rendering is replaced.
    """
    EventManager.reset_instance()
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.initialize(None, tmp_path, events, None)
    renders = []

    def entrypoint_commands(service):
        env.services_managers = [service]
        script = tmp_path / f"entrypoint_{service.service_name}.sh"
        env.generate_entrypoint_with_structured_args(
            service, {}, "run_timestamp", script, script
        )
        return [
            entry["command"]
            for entry in renders[-1]["structured_commands"]["pre_run_cmds"]
        ]

    handler = _WarningRecords()
    level = env.logger.level
    env.logger.setLevel(logging.WARNING)
    env.logger.addHandler(handler)
    try:
        with patch.object(
            env,
            "generate_from_template",
            side_effect=lambda *args, **kwargs: renders.append(kwargs),
        ):
            yield env, handler.records, entrypoint_commands
    finally:
        env.logger.removeHandler(handler)
        env.logger.setLevel(level)
        EventManager.reset_instance()


def test_docker_compose_logs_a_refusal_and_keeps_that_command_unresolved(
    compose_environment,
):
    _, records, entrypoint_commands = compose_environment
    refused = "run --addr=@{server:ip:integer}"
    service = SimpleNamespace(
        service_name="server",
        run_cmd={"pre_run_cmds": [refused, "run --addr=@{server:ip:dotted}"]},
    )

    commands = entrypoint_commands(service)

    assert commands == [refused, "run --addr=$(resolve_hostname server dotted)"]
    assert [record.levelno for record in records] == [logging.WARNING]
    message = records[0].getMessage()
    assert message.startswith(
        f"Failed to resolve placeholders in command '{refused}': "
    )
    assert (
        "docker_compose cannot resolve the integer IP format for @{server:ip:integer}"
        in message
    )


def test_docker_compose_keeps_a_secondary_endpoint_on_a_port_unresolved(
    compose_environment,
):
    _, records, entrypoint_commands = compose_environment
    refused = "run --port=@{server:port[bgp_c]}"
    service = SimpleNamespace(
        service_name="server",
        secondary_endpoints={"bgp_c": "10.0.0.2"},
        run_cmd={"pre_run_cmds": [refused, "run --addr=@{server:ip[bgp_c]:dotted}"]},
    )

    commands = entrypoint_commands(service)

    assert commands == [refused, "run --addr=10.0.0.2"]
    assert [record.levelno for record in records] == [logging.WARNING]
    message = records[0].getMessage()
    assert message.startswith(
        f"Failed to resolve placeholders in command '{refused}': "
    )
    assert (
        "docker_compose takes a secondary endpoint only on ip, not port, "
        "for @{server:port[bgp_c]}"
    ) in message


def _touch_rendered_file(*args, **kwargs):
    """Stand in for generate_from_template: create the file it would render."""
    Path(kwargs["rendered_out_file"]).touch()


def test_localhost_logs_a_refusal_and_keeps_that_command_unresolved(tmp_path):
    EventManager.reset_instance()
    env = LocalhostSingleContainerEnvironment(
        LocalhostSingleContainerConfig(),
        str(tmp_path),
        "network_environment",
        "localhost_single_container",
        EventManager(),
    )
    test_config = SimpleNamespace(name="refused placeholder")
    env.initialize(test_config, str(tmp_path), EventManager(), None)
    refused = "run --addr=@{server:ip:hex}"
    service = SimpleNamespace(
        service_name="server",
        role="server",
        run_cmd=[refused, "run --addr=@{server:ip:dotted}"],
    )
    env.update_environment(
        execution_environment=[],
        global_config=SimpleNamespace(
            docker=SimpleNamespace(force_build_docker_image=False)
        ),
        plugin_manager=MagicMock(),
        services_managers=[service],
        test_config=test_config,
    )
    handler = _WarningRecords()
    level = env.logger.level
    env.logger.setLevel(logging.WARNING)
    env.logger.addHandler(handler)
    try:
        with (
            patch.object(env, "build_base_service_image", return_value="base:latest"),
            patch.object(env, "ensure_service_images_available", return_value={}),
            patch.object(env, "verify_dockerfile_ready", return_value=True),
            patch.object(env, "build_environment_image"),
            patch.object(
                env, "generate_from_template", side_effect=_touch_rendered_file
            ),
        ):
            env.generate_environment_services({}, "run_timestamp")
    finally:
        env.logger.removeHandler(handler)
        env.logger.setLevel(level)
        EventManager.reset_instance()

    assert service.run_cmd == [refused, "run --addr=127.0.0.1"]
    assert [record.levelno for record in handler.records] == [logging.WARNING]
    message = handler.records[0].getMessage()
    assert message.startswith(
        f"Failed to resolve placeholders in command '{refused}': "
    )
    assert (
        "localhost_single_container cannot resolve the hex IP format "
        "for @{server:ip:hex}"
    ) in message

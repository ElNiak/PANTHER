from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.network_resolution import (
    NetworkResolutionContext,
    NetworkServiceInfo,
)
from panther.core.exceptions import (
    EnvironmentResolutionException,
    PlaceholderParsingException,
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
from panther.plugins.environments.network_environment.localhost_single_container.localhost_network_resolver import (
    LocalhostNetworkResolver,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.placeholder_parser import (
    PlaceholderParser,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_network_resolver import (
    ShadowNetworkResolver,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)

#: Placeholders whose bracket is empty or holds only whitespace.
NAMELESS_BRACKETS = [
    "@{server:ip[]}",
    "@{server:ip[]:dotted}",
    "@{server:ip[ ]}",
    "@{server:ip[ \t]:dotted}",
    "@{ bgp-peer_2 : ip []: hex }",
    "@{A9:service_name[]}",
    "@{server:nope[]}",
]

#: Shell, Perl and Python text that holds an empty bracket and no placeholder.
OTHER_TEXTS = [
    "git log @{upstream} --format=a:b[]} --tags=[]",
    "perl -e 'print @{$r ? $r : []}'",
    'echo "@{FILE:-[]}" "${files[@]}"',
    "python3 -c 'print(\"@{0:x[]}\")'",
]


def test_placeholder_pattern_classic_three_tuple():
    m = PlaceholderParser.PLACEHOLDER_PATTERN.fullmatch("@{ivy_tester:ip:hex}")
    assert m is not None
    assert m.group(1) == "ivy_tester"
    assert m.group(2) == "ip"
    # secondary_name slot empty
    assert m.group(3) is None
    assert m.group(4) == "hex"


def test_placeholder_pattern_secondary_endpoint():
    m = PlaceholderParser.PLACEHOLDER_PATTERN.fullmatch("@{ivy_tester:ip[bgp_c]:hex}")
    assert m is not None
    assert m.group(1) == "ivy_tester"
    assert m.group(2) == "ip"
    assert m.group(3) == "bgp_c"
    assert m.group(4) == "hex"


def test_placeholder_pattern_secondary_endpoint_no_format():
    m = PlaceholderParser.PLACEHOLDER_PATTERN.fullmatch("@{ivy_tester:ip[bgp_c]}")
    assert m is not None
    assert m.group(3) == "bgp_c"
    assert m.group(4) is None


def test_placeholder_pattern_two_tuple_legacy():
    m = PlaceholderParser.PLACEHOLDER_PATTERN.fullmatch("@{ivy_tester:ip}")
    assert m is not None
    assert m.group(2) == "ip"
    assert m.group(3) is None
    assert m.group(4) is None


def test_parse_placeholders_populates_secondary_name():
    parser = PlaceholderParser()
    infos = parser.parse_placeholders("foo @{ivy_tester:ip[bgp_c]:hex} bar")
    assert len(infos) == 1
    info = infos[0]
    assert info.service == "ivy_tester"
    assert info.attribute.value == "ip"
    assert info.secondary_name == "bgp_c"
    assert info.format_type.value == "hex"
    assert info.raw_placeholder == "@{ivy_tester:ip[bgp_c]:hex}"


def test_parse_placeholders_secondary_name_none_for_classic():
    parser = PlaceholderParser()
    infos = parser.parse_placeholders("foo @{ivy_tester:ip:hex} bar")
    assert len(infos) == 1
    assert infos[0].secondary_name is None
    assert infos[0].format_type.value == "hex"


def test_placeholder_pattern_rejects_empty_bracket():
    # Negative case: empty [] should NOT match (per the reviewer's finding)
    assert (
        PlaceholderParser.PLACEHOLDER_PATTERN.fullmatch("@{ivy_tester:ip[]:hex}")
        is None
    )


@pytest.mark.parametrize("raw", NAMELESS_BRACKETS)
def test_a_bracket_without_a_name_is_refused_by_name(raw):
    parser = PlaceholderParser()
    template = f"run --port=@{{server:port}} --addr={raw}"

    with pytest.raises(PlaceholderParsingException) as exc_info:
        parser.parse_placeholders(template)

    assert exc_info.value.context["resolution_context"]["placeholder"] == raw
    assert f"Failed to parse placeholder '{raw}': Empty secondary endpoint name" in str(
        exc_info.value
    )


@pytest.mark.parametrize("raw", NAMELESS_BRACKETS)
def test_a_bracket_without_a_name_counts_as_a_placeholder(raw):
    """The environments parse, and so refuse, only a command that has one.

    An empty bracket counts through the parser's check for one. A blank bracket
    matches PLACEHOLDER_PATTERN as well: its cases pin that has_placeholders
    answers and leaves the refusal to parse_placeholders.
    """
    assert PlaceholderParser().has_placeholders(f"run --addr={raw}") is True


def test_an_invalid_attribute_is_reported_before_a_bracket_without_a_name():
    with pytest.raises(PlaceholderParsingException) as exc_info:
        PlaceholderParser().parse_placeholders("run @{server:nope} @{server:ip[]}")

    assert "Invalid attribute 'nope'" in str(exc_info.value)
    assert "Empty secondary endpoint name" not in str(exc_info.value)


@pytest.mark.parametrize("text", OTHER_TEXTS)
def test_empty_brackets_outside_a_placeholder_are_left_alone(text):
    parser = PlaceholderParser()

    assert parser.has_placeholders(text) is False
    assert parser.parse_placeholders(text) == []


@pytest.mark.parametrize("raw", NAMELESS_BRACKETS)
@pytest.mark.parametrize(
    "resolver_class",
    [DockerComposeNetworkResolver, LocalhostNetworkResolver, ShadowNetworkResolver],
)
def test_every_resolver_refuses_a_bracket_without_a_name(resolver_class, raw):
    resolver = resolver_class()
    context = NetworkResolutionContext(environment_type="test")
    context.add_service(NetworkServiceInfo(service_name="server"))
    resolver.populate_service_network_info(context)

    with pytest.raises(EnvironmentResolutionException) as exc_info:
        resolver.resolve_network_placeholders(f"run --addr={raw}", context)

    assert f"placeholder '{raw}': Empty secondary endpoint name" in str(exc_info.value)


@pytest.mark.parametrize(
    "environment_class,resolver_class,hostname",
    [
        (DockerComposeEnvironment, DockerComposeNetworkResolver, "server"),
        (LocalhostSingleContainerEnvironment, LocalhostNetworkResolver, "127.0.0.1"),
        (ShadowNsEnvironment, ShadowNetworkResolver, "11.0.0.1"),
    ],
    ids=["docker_compose", "localhost_single_container", "shadow_ns"],
)
def test_each_environment_warns_for_the_nameless_bracket_alone(
    environment_class, resolver_class, hostname
):
    resolver = resolver_class()
    context = NetworkResolutionContext(environment_type="test")
    context.add_service(NetworkServiceInfo(service_name="server"))
    resolver.populate_service_network_info(context)
    environment = SimpleNamespace(network_resolver=resolver, logger=MagicMock())
    refused = "run --addr=@{server:ip[]}"
    perl = "perl -e 'print @{$r ? $r : []}' "

    resolved = [
        environment_class._resolve_placeholders_in_command(
            environment, command, context
        )
        for command in (refused, perl + "@{server:hostname}")
    ]

    assert resolved == [refused, perl + hostname]
    environment.logger.warning.assert_called_once()
    message = environment.logger.warning.call_args.args[0]
    assert "placeholder '@{server:ip[]}': Empty secondary endpoint name" in message


@pytest.mark.parametrize("raw", NAMELESS_BRACKETS)
def test_docker_compose_warns_and_keeps_only_those_commands_unresolved(tmp_path, raw):
    EventManager.reset_instance()
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    refused = [
        f"run --addr={raw}",
        f"run --name=@{{server:hostname}} --addr={raw}",
    ]
    service = SimpleNamespace(
        service_name="server",
        run_cmd={"pre_run_cmds": [*refused, "run --addr=@{server:ip:dotted}"]},
    )
    script = tmp_path / "entrypoint_server.sh"
    try:
        env.initialize(None, tmp_path, events, None)
        env.services_managers = [service]
        with (
            patch.object(env, "generate_from_template") as render,
            patch.object(env.logger, "warning") as warning,
        ):
            env.generate_entrypoint_with_structured_args(
                service, {}, "run_timestamp", script, script
            )
    finally:
        EventManager.reset_instance()

    structured = render.call_args.kwargs["structured_commands"]
    assert [entry["command"] for entry in structured["pre_run_cmds"]] == [
        *refused,
        "run --addr=$(resolve_hostname server dotted)",
    ]
    messages = [call.args[0] for call in warning.call_args_list]
    assert len(messages) == len(refused)
    for command, message in zip(refused, messages):
        assert message.startswith(
            f"Failed to resolve placeholders in command '{command}': "
        )
        assert f"placeholder '{raw}': Empty secondary endpoint name" in message

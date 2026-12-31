"""Shadow NS network simulator configuration schema."""

import re
from typing import Any, ClassVar, List, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from panther.config.core.components.field_coercion import refuse_boolean
from panther.config.core.models.environment import NetworkEnvironmentConfig
from panther.config.core.validators import shadow_time_validator

# Whole seconds: digits alone, or digits immediately followed by 's'.
_STOP_TIME = re.compile(r"[0-9]+s?")


class GeneralConfig(BaseModel):
    """General configuration for Shadow NS."""

    # Before pydantic 2.10, 'model_' was a protected namespace and the
    # model_unblocked_syscall_latency field warned at import.
    model_config = ConfigDict(protected_namespaces=())

    stop_time: str = Field(
        default="300s",
        description="The total simulation time in seconds -> use experiment duration",
    )

    @field_validator("stop_time", mode="before")
    @classmethod
    def validate_stop_time(cls, v: Any) -> str:
        """Convert integer seconds to string format with 's' suffix.

        Only whole seconds are accepted. The template writes the value
        unquoted into Shadow's YAML, and the environment's wall-clock timeouts
        read it back as a whole number of seconds. The accepted values map onto
        themselves, so a config rebuilt from a loaded one validates again.

        Args:
            v: The declared stop time.

        Returns:
            The stop time as a seconds string, such as '300s' for 300.

        Raises:
            ValueError: The stop time is not a non-negative int (a bool is
                refused), nor a string of digits alone or digits immediately
                followed by 's'.
        """
        whole_int = isinstance(v, int) and not isinstance(v, bool) and v >= 0
        whole_str = isinstance(v, str) and _STOP_TIME.fullmatch(v) is not None
        if not (whole_int or whole_str):
            raise ValueError(
                f"general.stop_time must be a whole number of seconds: a "
                f"non-negative integer, or digits followed by 's', such as "
                f"'300s'; got {v!r}"
            )
        return shadow_time_validator(cls, v)

    model_unblocked_syscall_latency: bool = Field(
        default=False, description="Add latency for unblocked system calls"
    )


class ExperimentalConfig(BaseModel):
    """Experimental features configuration."""

    strace_logging_mode: str = Field(
        default="standard", description="Options: 'none', 'standard', 'detailed'"
    )


# The characters str.splitlines() splits on.
_LINE_BREAKS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85  ")


class NetworkNodeConfig(BaseModel):
    """Network node configuration."""

    id: int = Field(..., description="ID of the network node")
    bandwidth_down: str = Field(default="100 Gbit", description="Download bandwidth")
    bandwidth_up: str = Field(default="100 Gbit", description="Upload bandwidth")

    @field_validator("id", mode="before")
    @classmethod
    def refuse_boolean_numbers(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false as a node id, before it could be read as 1 or 0.

        Args:
            value: The declared number, as given.
            info: The field being validated.

        Returns:
            The number, unchanged.

        Raises:
            ValueError: If the number is True or False.
        """
        return refuse_boolean(value, info.field_name)

    @field_validator("bandwidth_down", "bandwidth_up")
    @classmethod
    def validate_bandwidth(cls, v: str, info: ValidationInfo) -> str:
        """Refuse a bandwidth that would break the GML's quoted string.

        Args:
            v: The declared bandwidth.
            info: The field being validated.

        Returns:
            The bandwidth, unchanged.

        Raises:
            ValueError: The bandwidth holds a double quote or any character
                str.splitlines() splits on. In the rendered `inline: |` block,
                a newline, a carriage return, NEL, LS and PS are YAML line
                breaks that split the GML line, and PyYAML refuses a vertical
                tab, a form feed and U+001C to U+001E as unprintable; either way
                the file no longer reads.
        """
        if any(char == '"' or char in _LINE_BREAKS for char in v):
            raise ValueError(
                f"network.graph.nodes {info.field_name} must not hold a double "
                f"quote or a line break, since the GML writes it inside a quoted "
                f"string: {v!r}"
            )
        return v


class NetworkEdgeConfig(BaseModel):
    """Network edge configuration."""

    source: int = Field(..., description="Source node ID for the edge")
    target: int = Field(..., description="Target node ID for the edge")
    latency: int = Field(default=10, description="Latency of the edge in milliseconds")
    jitter: int = Field(default=10, description="Jitter of the edge in milliseconds")
    packet_loss: float = Field(
        default=0.0,
        description=(
            "Packet loss rate. PANTHER's Ivy QUIC tester does not send lost data "
            "again, so a test with loss can fail for that reason alone"
        ),
    )

    @field_validator("source", "target", "latency", "jitter", mode="before")
    @classmethod
    def refuse_boolean_numbers(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false as an edge's end, latency or jitter, not read as 1 or 0.

        Args:
            value: The declared number, as given.
            info: The field being validated.

        Returns:
            The number, unchanged.

        Raises:
            ValueError: If the number is True or False.
        """
        return refuse_boolean(value, info.field_name)


class NetworkGraphConfig(BaseModel):
    """Network graph configuration."""

    type: str = Field(default="gml", description="Options: '1_gbit_switch', 'gml'")
    nodes: List[NetworkNodeConfig] = Field(
        default_factory=list, description="List of network nodes"
    )
    edges: List[NetworkEdgeConfig] = Field(
        default_factory=list, description="List of network edges"
    )

    @field_validator("type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        """Accept only the two graph types Shadow reads.

        Args:
            v: The declared graph type.

        Returns:
            The graph type, unchanged.

        Raises:
            ValueError: The type is neither 'gml' nor '1_gbit_switch'.
        """
        if v not in ("gml", "1_gbit_switch"):
            raise ValueError(
                f"network.graph.type must be 'gml' or '1_gbit_switch', not {v!r}"
            )
        return v

    @model_validator(mode="after")
    def validate_nodes_and_edges(self) -> "NetworkGraphConfig":
        """Refuse a graph whose nodes and edges Shadow cannot use.

        Returns:
            The graph, unchanged.

        Raises:
            ValueError: The built-in '1_gbit_switch' also declares nodes or
                edges, or a 'gml' graph declares nodes but no edges.
        """
        if self.type == "1_gbit_switch":
            declared = [name for name in ("nodes", "edges") if getattr(self, name)]
            if declared:
                fields = " and ".join(f"network.graph.{name}" for name in declared)
                raise ValueError(
                    f"network.graph.type '1_gbit_switch' is Shadow's built-in "
                    f"one-vertex graph and takes no {fields}"
                )
        elif self.nodes and not self.edges:
            raise ValueError(
                "network.graph declares nodes but no network.graph.edges: "
                "Shadow has no route between nodes without edges"
            )
        return self

    @model_validator(mode="after")
    def validate_node_and_edge_ids(self) -> "NetworkGraphConfig":
        """Refuse a 'gml' graph with missing, repeated or undeclared node ids.

        The template puts every Shadow host on node 0, and the GML is written
        undirected, so an edge (a, b) and an edge (b, a) are the same edge.
        Whether the declared graph is connected is not checked.

        Returns:
            The graph, unchanged.

        Raises:
            ValueError: The graph declares edges but no nodes, declares one
                node id twice, declares nodes but none with id 0, has an edge
                naming a node id that no node declares, or declares the edge
                between two nodes more than once.
        """
        if self.type != "gml":
            return self
        if self.edges and not self.nodes:
            raise ValueError(
                "network.graph declares edges but no network.graph.nodes: "
                "the edges would name nodes the graph does not have"
            )
        ids = set()
        for node in self.nodes:
            if node.id in ids:
                raise ValueError(
                    f"network.graph.nodes declares node id {node.id} more than once"
                )
            ids.add(node.id)
        if ids and 0 not in ids:
            raise ValueError(
                "network.graph.nodes declares no node with id 0, the node the "
                "template puts every Shadow host on"
            )
        pairs = set()
        for edge in self.edges:
            for end in (edge.source, edge.target):
                if end not in ids:
                    raise ValueError(
                        f"network.graph.edges has an edge from {edge.source} to "
                        f"{edge.target}, and node id {end} is not declared in "
                        f"network.graph.nodes"
                    )
            pair = frozenset((edge.source, edge.target))
            if pair in pairs:
                raise ValueError(
                    f"network.graph.edges declares the edge between nodes "
                    f"{edge.source} and {edge.target} more than once (the graph "
                    f"is undirected, so ({edge.source}, {edge.target}) and "
                    f"({edge.target}, {edge.source}) are the same edge)"
                )
            pairs.add(pair)
        return self


class NetworkConfig(BaseModel):
    """Network configuration."""

    # TODO: let each Shadow host choose its network node (every host sits on node 0:
    # HostConfig.network_node_id is declared under hosts, but the template ignores it)
    latency: int = Field(
        default=10,
        description=(
            "Latency in milliseconds of the default one-node graph's edge to "
            "itself; ignored when network.graph declares nodes or is "
            "'1_gbit_switch'"
        ),
    )
    jitter: int = Field(
        default=10,
        description=(
            "Jitter in milliseconds of the default one-node graph's edge to "
            "itself; ignored when network.graph declares nodes or is "
            "'1_gbit_switch'"
        ),
    )
    packet_loss: float = Field(
        default=0.0,
        description=(
            "Packet loss rate of the default one-node graph's edge to itself; "
            "ignored when network.graph declares nodes or is '1_gbit_switch'. "
            "PANTHER's Ivy QUIC tester does not send lost data again, so a test "
            "with loss can fail for that reason alone"
        ),
    )
    graph: NetworkGraphConfig = Field(
        default_factory=NetworkGraphConfig,
        description=(
            "Network graph; a 'gml' graph with no nodes is one node whose edge "
            "to itself takes this block's latency, jitter and packet_loss, and "
            "'1_gbit_switch' is Shadow's built-in switch. The template puts "
            "every Shadow host on node 0; how Shadow routes a declared graph "
            "with no edge from node 0 to itself was not measured"
        ),
    )

    @field_validator("latency", "jitter", mode="before")
    @classmethod
    def refuse_boolean_numbers(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false as the default edge's latency or jitter, not as 1 or 0.

        Args:
            value: The declared number, as given.
            info: The field being validated.

        Returns:
            The number, unchanged.

        Raises:
            ValueError: If the number is True or False.
        """
        return refuse_boolean(value, info.field_name)

    def graph_gml(self) -> Optional[str]:
        """Render the network graph as the GML text Shadow reads inline.

        A graph with no nodes gives one node (id 0, 100 Gbit each way) and one
        edge from it to itself, carrying this block's latency, jitter and
        packet_loss. Otherwise each declared node gives one GML node with its
        own bandwidths, and each declared edge one GML edge with its own
        latency, jitter and packet_loss.

        Returns:
            The GML text, without a trailing newline, or None when the graph is
            Shadow's built-in '1_gbit_switch', which takes no inline graph.
        """
        if self.graph.type == "1_gbit_switch":
            return None
        if self.graph.nodes:
            nodes = self.graph.nodes
            edges = self.graph.edges
        else:
            nodes = [NetworkNodeConfig(id=0)]
            edges = [
                NetworkEdgeConfig(
                    source=0,
                    target=0,
                    latency=self.latency,
                    jitter=self.jitter,
                    packet_loss=self.packet_loss,
                )
            ]
        lines = ["graph [", "  directed 0"]
        for node in nodes:
            lines += [
                "  node [",
                f"    id {node.id}",
                f'    host_bandwidth_down "{node.bandwidth_down}"',
                f'    host_bandwidth_up "{node.bandwidth_up}"',
                "  ]",
            ]
        for edge in edges:
            lines += [
                "  edge [",
                f"    source {edge.source}",
                f"    target {edge.target}",
                f'    latency "{edge.latency} ms"',
                f'    jitter "{edge.jitter} ms"',
                f"    packet_loss {edge.packet_loss}",
                "  ]",
            ]
        lines.append("]")
        return "\n".join(lines)


class HostOptionDefaultsConfig(BaseModel):
    """Host option defaults configuration."""

    pcap_enabled: bool = Field(
        default=True, description="Enable PCAP capture for all hosts"
    )


class HostConfig(BaseModel):
    """Host configuration."""

    network_node_id: int = Field(default=0, description="Network node ID")
    ip_addr: str = Field(default="11.0.0.1", description="IP address")
    start_time: str = Field(default="1s", description="Start time of the process")

    @field_validator("network_node_id", mode="before")
    @classmethod
    def refuse_boolean_numbers(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false as a host's network node, not read as 1 or 0.

        Args:
            value: The declared number, as given.
            info: The field being validated.

        Returns:
            The number, unchanged.

        Raises:
            ValueError: If the number is True or False.
        """
        return refuse_boolean(value, info.field_name)


class HostsConfig(BaseModel):
    """Hosts configuration."""

    server: HostConfig = Field(
        default_factory=HostConfig, description="Server configuration"
    )
    client: HostConfig = Field(
        default_factory=lambda: HostConfig(ip_addr="11.0.0.2", start_time="5s"),
        description="Client configuration",
    )


class ShadowNSConfig(NetworkEnvironmentConfig):
    """Shadow Network Simulator environment configuration.

    Discrete-event network simulation using Shadow NS for reproducible
    protocol testing with configurable topology, latency, jitter, and
    packet loss. Runs real application binaries inside a simulated
    network without requiring actual network hardware.

    Warning:
        Not all implementations are compatible with Shadow due to
        missing system call support. Test compatibility before
        deploying production experiments. See ``incompatibility``
        field for known conflicts.

    Inherited from NetworkEnvironmentConfig:
        enabled (bool): Must stay true: false is refused at load. Default: True.

    Example YAML::

        network_environment:
          type: shadow_ns
          general:
            stop_time: "300s"
          network:
            latency: 10
            jitter: 10
            packet_loss: 0.0
          hosts:
            server:
              ip_addr: "11.0.0.1"
            client:
              ip_addr: "11.0.0.2"
              start_time: "5s"

    Troubleshooting:
        - **Unsupported syscall crashes**: check Shadow docs for supported calls
        - **Slow simulation**: reduce complexity or restrict packet capture
        - **Resource unavailable errors**: increase Docker container limits
        - **Debug tip**: enable ``strace_logging_mode: detailed`` in experimental
    """

    # The Shadow config this environment renders applies no execution environment.
    applies_execution_environments: ClassVar[bool] = False

    type: str = Field(default="shadow_ns", description="Network environment type")
    incompatibility: List[str] = Field(
        default_factory=lambda: ["strace", "gperf_cpu", "gperf_heap"],
        description=(
            "Execution environment plugin names (as in a test's "
            "execution_environment `type`, matched exactly, case-sensitive) "
            "whose refusal message cites this list. This environment applies no "
            "execution environment: loading the configuration refuses a test "
            "that declares any, before any image is built, naming the listed "
            "ones as incompatible and an unlisted one in a generic group."
        ),
    )
    general: GeneralConfig = Field(
        default_factory=GeneralConfig, description="General configuration"
    )
    experimental: ExperimentalConfig = Field(
        default_factory=ExperimentalConfig, description="Experimental features"
    )
    network: NetworkConfig = Field(
        default_factory=NetworkConfig, description="Network configuration"
    )
    host_option_defaults: HostOptionDefaultsConfig = Field(
        default_factory=HostOptionDefaultsConfig, description="Default host options"
    )
    hosts: HostsConfig = Field(
        default_factory=HostsConfig, description="Hosts configuration"
    )

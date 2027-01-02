"""Service configuration models."""

import ipaddress
import posixpath
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, ClassVar, Dict, List, Optional, Tuple, Union

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ..base import BaseConfig
from ..validators import (
    create_enum_validator,
    implementation_type_validator,
    protocol_role_validator,
)
from .global_config import ServiceDockerOverrideConfig

#: The container paths the Docker Compose template mounts in every service:
#: its log folder, its entrypoint, the shared log volume, the coordination
#: folder, the ticket folder (twice) and the /dev/shm tmpfs.
_PANTHER_MOUNT_TARGETS = (
    "/app/logs",
    "/app/entrypoint.sh",
    "/app/sync_logs",
    "/app/coordination",
    "/opt/ticket",
    "/opt/tickets",
    "/dev/shm",
)
#: The certificate folder. Docker Compose mounts PANTHER's certificate pair
#: there in a service that sets generate_new_certificates, and in one whose run
#: command names the folder and whose volumes mount nothing on it, in it or on
#: /opt, nor on a path whose $VAR could lead there. Localhost and Shadow, which
#: ignore volumes, mount it for both kinds of service whatever their volumes, at
#: /opt/<service>/certs, or at the folder itself for a formal verification tester.
CERTIFICATE_MOUNT_TARGET = "/opt/certs"
#: A braced variable holding a ':', such as ${VAR:-default} or ${VAR:?message}.
_BRACED_VARIABLE_WITH_A_COLON = re.compile(r"\$\{[^}]*:")
#: The words a volume's mode may hold. Docker Compose reads all but the last
#: three in its short volume syntax. Those three are older modes: it accepts
#: them and does nothing with them, as with any word it does not know.
_VOLUME_MODES = (
    "ro",
    "rw",
    "z",
    "Z",
    "nocopy",
    "private",
    "rprivate",
    "shared",
    "rshared",
    "slave",
    "rslave",
    "consistent",
    "cached",
    "delegated",
)
#: A variable, such as $DATA, ${DATA} or ${DATA-${OTHER}}: a braced one may hold
#: others, one level deep.
_VARIABLE = r"\$\w+|\$\{(?:[^$}]|\$(?!\{)|\$\{[^}]*\})*\}"
#: Text that is only variables.
_ONLY_VARIABLES = re.compile(f"(?:{_VARIABLE})+")


def _container_path(volume: str) -> str:
    """Return a volume's container path as written.

    The path is the entry itself when it holds no ':'; otherwise the part after
    the first ':', up to any ':mode'.

    Args:
        volume: A configured volume entry.

    Returns:
        The container path, as written.
    """
    host, separator, rest = volume.partition(":")
    return rest.partition(":")[0] if separator else host


def normalised_container_path(path: str) -> str:
    """Return a container path with '.', '..', repeated and trailing '/' folded.

    posixpath.normpath keeps two leading slashes as written, so a leading run
    of slashes is then collapsed to one.

    Args:
        path: A container path, as written.

    Returns:
        The path in the one form two mounts on the same target share.
    """
    return re.sub(r"^/+", "/", posixpath.normpath(path))


def volume_mount_target(volume: Union[str, Dict[str, Any]]) -> str:
    """Return the container path a service manager's volume mounts on.

    Args:
        volume: The volume as text, or as a mapping whose ``container`` holds
            the container path, with or without a ':mode'.

    Returns:
        str: The container path without its ``:mode``, folded as
        normalised_container_path folds it.
    """
    if isinstance(volume, dict):
        path = str(volume.get("container", "")).partition(":")[0]
    else:
        path = _container_path(str(volume))
    return normalised_container_path(path)


def _refuse_a_volume_onto_a_mounted_path(
    volumes: List[str], certificates: bool
) -> None:
    """Refuse a volume onto a container path that is already mounted.

    Docker Compose's template mounts PANTHER's own paths in every service; a
    volume onto one of them, or onto a path an earlier volume of the service
    mounts, would put two mounts on one container path. /opt/certs counts as
    PANTHER's only when the service sets generate_new_certificates: without
    it, under Docker Compose a volume there replaces the pair PANTHER would
    mount for a run command that names the folder; Localhost and Shadow ignore
    the volume and mount the pair. A service config does not know its network
    environment, so such a volume is refused under every one, though only
    Docker Compose mounts volumes. Paths are compared with '.', '..', repeated
    and trailing '/' folded, and without any ':mode'. The mounts a tester adds
    to its manager after the config loads are not seen here.

    Args:
        volumes: The service's volumes, each already read as a path.
        certificates: Whether the service sets generate_new_certificates.

    Raises:
        ValueError: When a volume's container path is one PANTHER mounts, or
            one an earlier volume of the service mounts.
    """
    panther_targets = list(_PANTHER_MOUNT_TARGETS)
    if certificates:
        panther_targets.append(CERTIFICATE_MOUNT_TARGET)
    earlier = {}
    for volume in volumes:
        target = volume_mount_target(volume)
        if target in panther_targets:
            raise ValueError(
                f"volume {volume!r} mounts onto {target}, which PANTHER mounts "
                "itself in every Docker Compose service (checked under every "
                "network environment)"
            )
        if target in earlier:
            raise ValueError(
                f"volume {volume!r} mounts onto {target}, which an earlier "
                f"volume {earlier[target]!r} of the service already mounts"
            )
        earlier[target] = volume


def _refuse_a_volume_mode_docker_compose_does_not_know(volume: str) -> None:
    """Refuse what follows a volume's container path unless it is one mode.

    Docker Compose ignores a mode it does not know, so that a misspelt ro would
    leave the mount writable. It refuses most of the empty parts and the parts
    too many only when the test is deployed, and ignores the rest: a part after
    z or Z, which it reads as a drive letter, and a mode that is only commas.

    A mode is a word of _VOLUME_MODES or several with commas between them; an
    empty item beside a mode, as in 'ro,', is let through, since the mode
    counts. A word holding a '$' is not checked: Docker Compose expands it at
    deploy. A host part that is only variables may hold a Windows drive letter,
    and Docker Compose then reads the container path one part later: a part
    there that may be a path is taken as one.

    Args:
        volume: A volume whose container path was accepted. A ':' inside a
            variable's braces, as in ${DATA-${DRIVE}:/data}, belongs to the
            variable and starts no new part.

    Raises:
        ValueError: When a part after the container path is empty, there is
            more than one, or the mode holds a word Docker Compose does not
            know.
    """
    hidden = re.sub(_VARIABLE, lambda found: found[0].replace(":", "\0"), volume)
    host, *rest = [part.replace("\0", ":") for part in hidden.split(":")]
    after_target = rest[1:]
    if (
        after_target
        and _ONLY_VARIABLES.fullmatch(host)
        and after_target[0].startswith(("/", "$"))
    ):
        after_target = after_target[1:]
    if not after_target:
        return
    if any(not part.strip(",") for part in after_target):
        raise ValueError(
            f"volume {volume!r} has an empty mode or part after its container "
            "path: write HOST:CONTAINER or HOST:CONTAINER:MODE (checked under "
            "every network environment)"
        )
    if len(after_target) > 1:
        raise ValueError(
            f"volume {volume!r} has a part too many, {after_target[-1]!r}: write "
            "HOST:CONTAINER or HOST:CONTAINER:MODE (checked under every network "
            "environment)"
        )
    # A variable may hold a comma of its own, as in ${MODE-ro,z}
    mode = re.sub(_VARIABLE, "$", after_target[0])
    for word in mode.split(","):
        if word and "$" not in word and word not in _VOLUME_MODES:
            raise ValueError(
                f"volume {volume!r} has the mode {word!r}, which Docker Compose "
                f"does not know: write one of {', '.join(_VOLUME_MODES)}, or "
                "several with commas between them (checked under every network "
                "environment)"
            )


class Parameter(BaseModel):
    """Configuration parameter."""

    value: Optional[str] = None
    description: Optional[str] = None


class VersionBase(BaseModel):
    """Base version configuration."""

    version: str = ""
    commit: str = ""
    dependencies: List[Dict[str, str]] = Field(default_factory=list)


class ImplementationType(str, Enum):
    """Classification of a service's role in the test topology.

    IUT = "Implementation Under Test" -- the protocol software being tested
    (e.g., picoquic, aioquic, quiche).
    TESTERS = formal verification or testing tools that generate/check traffic
    against the IUT (e.g., panther_ivy).
    """

    IUT = "iut"
    TESTERS = "testers"


class ProtocolRole(str, Enum):
    """Protocol role enumeration."""

    SERVER = "server"
    CLIENT = "client"
    PEER = "peer"


class RestartPolicy(str, Enum):
    """Docker restart policy."""

    NO = "no"
    ALWAYS = "always"
    ON_FAILURE = "on-failure"
    UNLESS_STOPPED = "unless-stopped"


class NetworkConfig(BaseConfig):
    """Network configuration for services."""

    interface: str = Field(
        "eth0",
        description="Network interface",
        examples=["eth0", "lo", "br0"],
        json_schema_extra={"category": "network"},
    )
    port: int = Field(
        4443,
        ge=1,
        le=65535,
        description="Network port",
        examples=[4443, 8080, 443],
        json_schema_extra={"widget_type": "port", "category": "network"},
    )
    host: str = Field(
        "localhost",
        description="Host address",
        examples=["localhost", "0.0.0.0", "192.168.1.1"],
        json_schema_extra={"category": "network"},
    )
    bind_address: Optional[str] = Field(
        None,
        description="Bind address",
        examples=["0.0.0.0", "127.0.0.1"],
        json_schema_extra={"category": "network"},
    )
    mtu: Optional[int] = Field(
        None,
        ge=68,
        le=65535,
        description="Maximum transmission unit",
        examples=[1500, 9000],
        json_schema_extra={"category": "network", "advanced": True},
    )

    @field_validator("port", mode="before")
    @classmethod
    def validate_port(cls, v):
        """Convert string/float to integer for port.

        None, as a form's emptied field gives, is left to the type check, which
        refuses it without the ERROR line that every value refused here logs.
        """
        if v is None:
            return v
        from ..components.field_coercion import validate_integer_field

        return validate_integer_field(v, "port")

    @field_validator("mtu", mode="before")
    @classmethod
    def validate_mtu(cls, v):
        """Convert string/float to integer for MTU."""
        if v is None:
            return v
        from ..components.field_coercion import validate_integer_field

        return validate_integer_field(v, "mtu")


class ProtocolConfig(BaseConfig):
    ## TODO check which verson is used in the protocol config
    """Protocol, role, and connectivity for a service.

    Defines which protocol a service speaks, its role, and -- for clients --
    which other service it connects to.  The ``target`` field references another
    key in the *same* ``TestConfig.services`` dict; this reference forms the
    directed edge in a topology graph (client -> server).

    Role semantics:
      - **server**: listens for incoming connections; no ``target`` needed.
      - **client**: initiates a connection to ``target`` (required).
      - **peer**: can both listen and connect.

    The ``version`` field is the *protocol specification* version (e.g.,
    ``rfc9000``, ``draft29``), distinct from ``ImplementationConfig.version``
    which tracks the *software implementation* version.

    Example YAML::

        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server   # must match a key in services dict
    """

    name: str = Field(
        ...,
        min_length=1,
        description="Protocol name",
        examples=["quic", "minip", "bgp"],
        json_schema_extra={"widget_type": "protocol_select"},
    )
    version: Optional[str] = Field(None, description="Protocol version")
    role: ProtocolRole = Field(..., description="Protocol role")
    target: Optional[str] = Field(None, description="Target service name (for clients)")

    # Allow extra fields for protocol-specific parameters

    @field_validator("role", mode="before")
    @classmethod
    def validate_role(cls, v):
        """Convert string to ProtocolRole enum."""
        return protocol_role_validator(cls, v)

    @model_validator(mode="before")
    @classmethod
    def validate_target(cls, values):
        """Validate target is set for clients."""
        if isinstance(values, dict):
            role = values.get("role")
            target = values.get("target")
            if role == ProtocolRole.CLIENT and not target:
                raise ValueError("Client services must specify a target")
        return values

    def get_default_port(self) -> Optional[int]:
        """Get this role's default port from the registered protocol class.

        The protocol class is the one home of a protocol's default ports: a
        server reads its ``get_default_server_port()``, a client its
        ``get_default_client_port()`` (0 means an ephemeral port).

        Returns:
            The default port, or ``None`` for a peer, for a protocol that is
            not registered, or for a class that does not define the getter
        """
        if self.role == ProtocolRole.SERVER:
            getter_name = "get_default_server_port"
        elif self.role == ProtocolRole.CLIENT:
            getter_name = "get_default_client_port"
        else:
            return None

        getter = getattr(self._protocol_class(), getter_name, None)
        return getter() if getter is not None else None

    def get_transport(self) -> Optional[str]:
        """Get the transport the registered protocol class declares.

        The protocol class's ``get_transport()`` names it, as ``"udp"`` or
        ``"tcp"``; the answer is the same for every role.

        Returns:
            The transport, or ``None`` for a protocol that is not registered
            or for a class that does not define the getter
        """
        getter = getattr(self._protocol_class(), "get_transport", None)
        return getter() if getter is not None else None

    def _protocol_class(self) -> Optional[type]:
        """Return the protocol class registered under this protocol's name.

        Returns:
            The registered class, or ``None`` when no protocol of this name is
            registered
        """
        from panther.plugins.core.plugin_decorators import get_protocol_plugins

        for protocol_class, metadata in get_protocol_plugins().values():
            if metadata["name"] == self.name:
                return protocol_class
        return None

    def requires_server_port(self) -> bool:
        """Check if protocol requires server port.

        Returns:
            True if protocol requires server port
        """
        return self.role == ProtocolRole.SERVER


class ImplementationConfig(BaseConfig):
    """Links a service to its software implementation and type (IUT or Tester).

    The ``name`` must match a registered plugin name (e.g., ``picoquic``,
    ``aioquic``, ``panther_ivy``).  The ``type`` determines whether this service
    is the software under test or a testing/verification tool.
    """

    name: str = Field(
        ...,
        min_length=1,
        description="Implementation name",
        examples=["picoquic", "aioquic", "quiche"],
        json_schema_extra={"widget_type": "implementation_select"},
    )
    type: ImplementationType = Field(..., description="Implementation type")
    version: Optional[str] = Field(None, description="Implementation version")
    version_config: Optional[Dict[str, Any]] = Field(
        None, description="Version configuration object with parameters"
    )
    shadow_compatible: bool = Field(
        False, description="Compatible with Shadow simulator"
    )
    gperf_compatible: bool = Field(
        True,
        description=(
            "Compatible with gperf profiling. The gperf_cpu and gperf_heap "
            "execution environments profile the services they select (the "
            "services their services list names, or every IUT without a list), "
            "except a service whose implementation sets this to false."
        ),
    )
    debug_compatible: bool = Field(
        True,
        description=(
            "Compatible with gdb debugging. The gdb execution environment "
            "debugs the services it selects (the services its services list "
            "names, or every IUT without a list), except a service whose "
            "implementation sets this to false."
        ),
    )

    # Allow extra fields for implementation-specific parameters
    # For example, panther_ivy might have a 'test' field

    @field_validator("type", mode="before")
    @classmethod
    def validate_type(cls, v):
        """Convert string to ImplementationType enum."""
        return implementation_type_validator(cls, v)

    # extra="allow" inherited from BaseConfig handles plugin-specific fields


@dataclass(frozen=True)
class DefaultVersionNote:
    """The line that names the version chosen for a service that names none.

    Any two notes are equal: a service whose version was chosen equals one that
    names that version, as in the configuration a run saves.

    Attributes:
        text: The line; empty when no version was chosen.
        on_console: Whether the console showed it while the service was built.
    """

    text: str = field(default="", compare=False)
    on_console: bool = field(default=False, compare=False)


class ServiceConfig(BaseConfig):
    """One Docker container running a protocol implementation.

    Each entry in ``TestConfig.services`` maps a **service name** (the dict key)
    to a ``ServiceConfig``.  The dict key is the service's identity -- it is used
    as the Docker container name and is the value other services reference via
    ``ProtocolConfig.target``.

    Example YAML::

        services:
          server:                        # <-- service name / container name
            implementation:
              name: picoquic
              type: iut
            protocol:
              name: quic
              version: rfc9000
              role: server
          client:
            implementation:
              name: aioquic
              type: iut
            protocol:
              name: quic
              role: client
              target: server             # <-- references the key above
    """

    VERSION_CLASS: ClassVar[Optional[type]] = None

    # True in a plugin's own config class: its start command is rendered from
    # the templates of the service's protocol, so loading a configuration
    # refuses a protocol that it has no such folder for. A class that inherits
    # the value does not count
    RENDERS_PROTOCOL_TEMPLATES: ClassVar[bool] = False

    implementation: ImplementationConfig = Field(
        ...,
        description="Implementation configuration",
        json_schema_extra={"category": "general"},
    )
    protocol: ProtocolConfig = Field(
        ...,
        description="Protocol configuration",
        json_schema_extra={"category": "general"},
    )
    network: Optional[NetworkConfig] = Field(
        None,
        description="Network configuration",
        json_schema_extra={"category": "network"},
    )
    environment: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Environment variables for the service's process. Values are text: quote a "
            "number or a boolean, since an unquoted 1 or true fails the config load. A "
            "value here replaces the implementation version file's env and a manager "
            "default such as RUST_LOG=info. On an IUT, PANTHER's own ROLE and "
            "IS_CLIENT (when protocol.role is set), and with a version configuration "
            "its PROOTPATH, ROOTPATH and MODEL_TYPE, replace a value set here, and one "
            "WARNING names each key replaced; on the Ivy tester, of those keys only "
            "ROLE replaces a value set here. On the Ivy tester, its architecture keys "
            "(PROTOCOL_MODEL_PATH, USE_APT_PROTOCOLS, PROTOCOL_TESTED, IVY_DEBUG, "
            "IVY_OPTI and BUILD_MODE), TEST_TYPE and, under Docker Compose in a test "
            "with a non-tester service, TEST_IMPL (the non-tester services' "
            "implementation names, each once, joined by commas) also replace a value "
            "set here; an IUT's TEST_IMPL is left as set here. An enabled execution "
            "environment sets a variable named after it in upper case (STRACE for "
            "strace, for example) to True, replacing a value set here. With a version "
            "configuration, a SOURCE_DIR set here feeds ROOTPATH and, on an IUT, "
            "PROOTPATH. A variable that the run command sets itself wins over a value "
            "set here. Under Docker Compose a value reaches the process as written, "
            "line breaks and quotes included, except for its dollars: $NAME, $(...), "
            "${NAME}, ${NAME:-default} and bash's other operations on one named "
            "variable expand, with a quote, a backslash or a backquote inside the "
            "braces kept as text, and $$ is one dollar, but a dollar inside $(...) "
            "is left for the command it runs. Docker Compose reads the dollars in "
            "its file first and refuses the file for a ${ that is not a closed "
            "${NAME...} on one line, where the name ends the brace or stands before "
            ":-, -, :+, +, :? or ?; outside a $(...), write such a ${ with $$, as in "
            "$${my.key}. Under Docker Compose the compose file "
            "writes SSLKEYLOGFILE, ZRTT_SSLKEYLOG_FILE, UID, GID and "
            "AUX_NETWORK_SUBNET with its own values and the entrypoint does not export "
            "a value set here for them, so the process keeps PANTHER's values "
            "(SSLKEYLOGFILE as /app/logs/artifacts/sslkeylogfile.txt), and a WARNING "
            "names each set here. Under Docker Compose a variable that names itself "
            "adds to the image's value once, as PATH: $PATH:/my/tools does, and "
            "any other name is read from this service's own variables, in "
            "whatever order they stand here, and else from the image's. When "
            "the image sets no P, $P:/mine is :/mine, and in a list of folders "
            "the empty part is the current folder; ${P:+$P:}/mine leaves it "
            "out. The value of a name that no shell can export, such as my.key, "
            "takes nothing from the image: a variable that names itself starts "
            "empty in it. A name not set here is the host's when it stands in "
            "that value itself and no other service sets it, and else empty. "
            "Under Docker Compose the variables also join the "
            "host environment of the docker compose command, so a PATH set here "
            "changes where docker is looked up, but a PATH that leads "
            "back to itself does not: docker is then looked up in the host's "
            "PATH. HOME, DOCKER_CONFIG, DOCKER_HOST, DOCKER_CONTEXT, "
            "DOCKER_TLS_VERIFY and DOCKER_CERT_PATH set here reach the service "
            "and leave that command the host's Docker settings and server; "
            "docker_host_override in the global docker section names another "
            "server. In a volume, $HOME is still the HOME that a service sets, "
            "the last one's when they differ, but one that names $DOCKER_HOST "
            "itself, or another of these DOCKER_ names, gets the host's value, or "
            "nothing when it sets none. Under Localhost each "
            "service's variables are exported in that service's own shell, so they "
            "reach no other service, and quotes, line breaks and dollars are read "
            "as Docker Compose's entrypoint reads them; at run time each /opt/ in a "
            "value becomes /opt/<service>/, except for the Ivy tester, and each "
            "/app/logs/ becomes /app/logs/<service>/. Under Shadow the paths move the "
            "same way, and no shell reads the value the program is given: only $NAME, "
            "in upper case, and ${NAME} expand, for a variable set before it, and any "
            "other dollar stays as written, such as that of $Name, $$NAME or \\$NAME"
        ),
        examples=[{"RUST_LOG": "debug"}],
        json_schema_extra={"widget_type": "key_value", "category": "docker"},
    )
    secondary_endpoints: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Optional name -> IPv4 address mapping for additional endpoints "
            "this service should expose, on top of its primary network IP. "
            "Materialized by the network environment plugin (e.g., docker_compose's "
            "auxiliary_network)."
        ),
        json_schema_extra={
            "widget_type": "key_value",
            "category": "network",
            "advanced": True,
        },
    )
    timeout: int = Field(
        60,
        ge=1,
        le=86400,
        description="Service timeout in seconds",
        examples=[30, 60, 120, 300],
        json_schema_extra={
            "widget_type": "spinner",
            "category": "general",
            "unit": "seconds",
        },
    )
    ports: List[str] = Field(
        default_factory=list,
        description="Port mappings (host:container, or host:container/udp or /tcp). "
        "Only Docker Compose publishes them; Localhost and Shadow do not",
        examples=["4443:4443", "4443:4443/udp", "8080:80"],
        json_schema_extra={"category": "network"},
    )
    volumes: List[str] = Field(
        default_factory=list,
        description=(
            "Mounts added to the service's container, as HOST:CONTAINER or "
            "HOST:CONTAINER:MODE, or a lone CONTAINER path for an anonymous "
            "volume. Only Docker Compose mounts them; Localhost and Shadow ignore "
            "them, but the checks below refuse a volume at load under every "
            "network environment. The container path must start with '/', so "
            "one that starts with a variable is refused at load. It must not be "
            "a path PANTHER mounts in every Docker Compose service (/app/logs, "
            "/app/entrypoint.sh, /app/sync_logs, /app/coordination, /opt/ticket, "
            "/opt/tickets, the /dev/shm tmpfs, and /opt/certs when "
            "generate_new_certificates is set), nor one an earlier volume of "
            "the service mounts: such a volume is refused at load. MODE is one "
            "of ro, rw, z, Z, nocopy, private, rprivate, shared, rshared, slave, "
            "rslave, consistent, cached and delegated, or several with commas "
            "between them: another word, an empty mode and a part after the mode "
            "are refused at load, but a word holding a $, such as $VAR or ${VAR}, "
            "is not checked. A host path "
            "that starts with '.' or '~' is made absolute against the directory "
            "panther runs from (and the user's home). A $VAR or ${VAR} variable "
            "is written to the compose file for Docker Compose to expand at "
            "deploy, an unset variable becoming empty; a braced variable holding "
            "a ':', such as ${VAR:-default}, is refused at load, since PANTHER "
            "reads a volume's parts at its first ':'. Any other host part must "
            "be a path starting with '/', '.' or '~': a named volume is refused "
            "at load, since the compose file declares only PANTHER's own"
        ),
        examples=["./data:/app/data"],
        json_schema_extra={"category": "docker"},
    )
    generate_new_certificates: bool = Field(
        False,
        description=(
            "Mount the self-signed certificate pair PANTHER generates for the "
            "test, cert.pem and key.pem, at /opt/certs in this service. The pair "
            "is generated and mounted even when this is false for a service whose "
            "run command names /opt/certs or a file in it. The command must hold "
            "the path as a word of its own: the value of a variable, a relative "
            "path and a path glued to a short option are not seen. Under Docker "
            "Compose the pair is not mounted in such a service when one of its "
            "volumes mounts on /opt/certs, on a path in it, or on /opt: that "
            "volume then wins, as does one whose container path holds a $VAR that "
            "could make it such a path. Localhost and Shadow ignore volumes: they "
            "mount the pair all the same and log a warning that names the volume. "
            "Their one container holds every service, so the pair is at "
            "/opt/<service>/certs there, which PANTHER writes in the command in "
            "place of /opt/certs; an Ivy tester keeps /opt/certs. The mount hides "
            "what the image holds in the folder, and the test's services share "
            "it: to keep your own files, use another folder or, under Docker "
            "Compose, mount a volume there. When this is true, a volume on "
            "/opt/certs is refused at load"
        ),
        json_schema_extra={"category": "security"},
    )
    command_override: Optional[str] = Field(
        None,
        description=(
            "Replaces the service's generated run command (binary and "
            "arguments): its first word is the binary and the rest its "
            "arguments. Execution-environment wrappers and the run timeout "
            "still apply to it. Under Docker Compose the entrypoint runs ldd on "
            "the binary from the run's working directory, so the first word "
            "must be a path to a dynamically linked executable; run a script "
            "through its interpreter, such as /bin/bash script.sh. The first "
            "word must contain a '/' (an absolute path, or ./name relative to "
            "the working directory): ldd reads a bare name from the working "
            "directory, while bash looks it up on PATH. The entrypoint runs the "
            "text with bash -c, which reads a double quote, a single quote, a "
            "backslash or a backtick after the first word as a shell does, so "
            "an unmatched quote makes bash -c fail before the command runs; the "
            "first word must hold none of them, since the ldd step reads it as "
            "written; every $ in the text is expanded earlier, when the "
            "entrypoint assigns the command (even inside single quotes), and a "
            "backslash does not stop it; bash -c then reads the expanded text. "
            "Where one of the experiment's service names ending in _server, "
            "_client, _tester or _iut stands at a host position (after the "
            "start, whitespace, =, @, a quote or ://, and before the end, "
            "whitespace, :, / or a quote), the entrypoint replaces it with the "
            "service's address when the name resolves; a name that does not "
            "resolve is kept, with a WARNING. The first word is no exception: "
            "a first word such as picoquic_server/run is rewritten, so write "
            "it as ./picoquic_server/run. Under Shadow no shell reads the text: "
            "the arguments end at the first >, no $ in them is expanded, and a "
            "first word that is not an absolute path is read from the working "
            "directory, not looked up on PATH"
        ),
        json_schema_extra={"category": "general", "advanced": True},
    )
    working_directory: Optional[str] = Field(
        None,
        description=(
            "Directory the service's run command starts in, replacing the one "
            "its manager generates. It is a path in the container and must start "
            "with '/': surrounding spaces are stripped, a blank value means it is "
            "not set, and any other value is refused at load, under every "
            "network environment. Under Docker Compose it is also the container's "
            "working_dir, so the compile and pre-run commands start there too. "
            "Under Docker Compose, a generated binary written relative to the "
            "generated directory (such as ./miniP_server) is made absolute "
            "against that directory first, so the same file runs; a "
            "command_override's binary is read from this directory. Under Shadow "
            "the program is not started in it: a binary that is not an absolute "
            "path is read from it, and nothing else uses it"
        ),
        json_schema_extra={"category": "docker", "advanced": True},
    )
    depends_on: List[str] = Field(
        default_factory=list,
        description="Service dependencies (started before this service)",
        json_schema_extra={"category": "general"},
    )
    restart_policy: RestartPolicy = Field(
        RestartPolicy.NO,
        description="Docker restart policy",
        examples=["no", "always", "on-failure"],
        json_schema_extra={"category": "docker"},
    )

    docker: Optional[ServiceDockerOverrideConfig] = Field(
        None,
        description="Per-service Docker build overrides (inherits from global if absent)",
        json_schema_extra={"category": "docker", "advanced": True},
    )

    # Service build/docker fields
    docker_image: Optional[str] = Field(
        None,
        description="Docker image name",
        json_schema_extra={"category": "docker", "advanced": True},
    )
    build_from_source: bool = Field(
        True,
        description="Build from source",
        json_schema_extra={"category": "docker", "advanced": True},
    )
    source_repository: Optional[str] = Field(
        None,
        description=(
            "URL of the repository that the program is cloned from when its image "
            "is built. No effect, except a WARNING, for frr_bgp, ping_pong, "
            "quant and the Ivy tester, whose images clone no such repository"
        ),
        json_schema_extra={"category": "docker", "advanced": True},
    )

    # Allow extra fields for service-specific parameters

    # Set by the service builder, and never written to a saved configuration
    _default_version_note: DefaultVersionNote = PrivateAttr(
        default_factory=DefaultVersionNote
    )

    @property
    def default_version_note(self) -> DefaultVersionNote:
        """The line naming the version chosen for this service, for a run's log.

        Its text is empty when the service names its version or none was chosen.
        """
        return self._default_version_note

    @classmethod
    def load_version(
        cls,
        version_configs_dir: Optional[str] = None,
        version: Optional[str] = None,
        protocol_version_override: Optional[str] = None,
        protocol_name: Optional[str] = None,
    ) -> Optional[VersionBase]:
        """Generic version loading using VERSION_CLASS.

        Subclasses set ``VERSION_CLASS`` to their VersionBase subclass.
        Default ``version_configs_dir`` is ``version_configs/`` next to the
        subclass's ``config_schema.py``.

        Args:
            version_configs_dir: Directory containing version YAML files.
            version: Specific version to load (e.g. ``'rfc9000'``).
            protocol_version_override: Protocol version from experiment config.
            protocol_name: The service's protocol. Not used here, where one
                folder serves every protocol; a subclass that keeps a folder
                of version files per protocol picks the folder by it.

        Returns:
            VERSION_CLASS instance, or ``None`` if VERSION_CLASS is not set.
        """
        import logging
        import os
        from pathlib import Path

        if cls.VERSION_CLASS is None:
            return None

        import yaml

        from ..utils.merge import deep_merge

        # Determine directory
        if version_configs_dir is None:
            import inspect

            src_file = inspect.getfile(cls)
            version_configs_dir = str(
                Path(os.path.dirname(src_file)) / "version_configs"
            )

        effective_version = protocol_version_override or version

        if effective_version:
            version_path = os.path.join(
                version_configs_dir, f"{effective_version}.yaml"
            )
            if not os.path.exists(version_path):
                raise FileNotFoundError(
                    f"Version config file not found: {version_path}"
                )
            with open(version_path) as f:
                raw_dict = yaml.safe_load(f) or {}
        else:
            # Load first YAML found (sorted for determinism)
            if not os.path.exists(version_configs_dir):
                logging.warning(
                    "Version configs directory %s not found, using defaults",
                    version_configs_dir,
                )
                return cls.VERSION_CLASS()
            version_files = sorted(
                f for f in os.listdir(version_configs_dir) if f.endswith(".yaml")
            )
            if not version_files:
                logging.warning(
                    "No version files found in %s, using defaults",
                    version_configs_dir,
                )
                return cls.VERSION_CLASS()
            version_path = os.path.join(version_configs_dir, version_files[0])
            with open(version_path) as f:
                raw_dict = yaml.safe_load(f) or {}

        # Merge with defaults using pure dict merge
        default_dict = cls.VERSION_CLASS().model_dump()
        merged = deep_merge(default_dict, raw_dict)
        return cls.VERSION_CLASS(**merged)

    @classmethod
    def create_with_protocol_context(
        cls, protocol: Optional[ProtocolConfig] = None
    ) -> "ServiceConfig":
        """Create config instance with optional protocol context.

        If ``VERSION_CLASS`` is set and *protocol* carries a version, the
        matching version config is loaded automatically.

        Args:
            protocol: Optional protocol configuration for context-aware creation

        Returns:
            Configuration instance
        """
        if (
            cls.VERSION_CLASS is not None
            and protocol
            and getattr(protocol, "version", None)
        ):
            try:
                version_config = cls.load_version(
                    protocol_version_override=protocol.version
                )
                return cls(version=version_config)
            except (FileNotFoundError, ValueError) as e:
                raise ValueError(
                    f"Could not load protocol version {protocol.version}: {e}"
                ) from e
        return cls()

    @field_validator("restart_policy", mode="before")
    @classmethod
    def validate_restart_policy(cls, v):
        """Read a restart policy, taking the boolean ``False`` as ``no``.

        YAML 1.1, which ``yaml.safe_load`` follows, reads an unquoted ``no``,
        ``off`` or ``false`` as the boolean ``False``, so ``False`` is taken
        as ``RestartPolicy.NO``. Every other value goes to the enum
        validator: a string is matched case-insensitively, and anything
        else, ``True`` included (an unquoted ``yes``, ``on`` or ``true``), is
        left to pydantic's enum check, which refuses it.
        """
        if v is False:
            return RestartPolicy.NO
        return create_enum_validator(RestartPolicy)(cls, v)

    @field_validator("timeout", mode="before")
    @classmethod
    def validate_timeout(cls, v):
        """Convert string/float to integer and validate timeout is positive."""
        from ..components.field_coercion import validate_integer_field

        return validate_integer_field(v, "timeout")

    @field_validator("ports", mode="before")
    @classmethod
    def refuse_an_integer_port_mapping(cls, v: Any) -> Any:
        """Refuse an integer among the port mappings, asking for quotes.

        YAML reads some mappings written without quotes, such as 8080:22, as
        one integer, which the type check would refuse without naming the
        cause. Every other value is left to the type check: an entry of another
        type, true or false included, and a ports value that is no collection
        of entries, such as text or a mapping.

        Args:
            v: The configured port mappings, as given.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: When an entry is an integer, naming every such entry.
        """
        if not isinstance(v, Collection) or isinstance(v, (str, bytes, Mapping)):
            return v
        integers = [
            str(entry)
            for entry in v
            if isinstance(entry, int) and not isinstance(entry, bool)
        ]
        if integers:
            if len(integers) == 1:
                found = (
                    f"entry {integers[0]} is an integer, not a HOST:CONTAINER mapping"
                )
            else:
                found = (
                    f"entries {', '.join(integers)} are integers, not HOST:CONTAINER "
                    "mappings"
                )
            raise ValueError(
                f"ports {found}: write HOST:CONTAINER in quotes, as in '8080:22' "
                "(YAML reads some mappings without quotes as one number)"
            )
        return v

    @field_validator("ports")
    @classmethod
    def validate_ports(cls, v: List[str]) -> List[str]:
        """Validate each port mapping, ``HOST:CONTAINER[/PROTOCOL]``.

        The container side may end in ``/udp`` or ``/tcp``, as in Docker
        Compose's ports list; a mapping may hold no whitespace. Each port
        number goes through ``validate_integer_field`` and must be in
        1-65535. Each mapping is read by :func:`read_port_mapping`, which
        holds these rules, and written back with both port numbers as plain
        integers and its suffix as written, so ``4443.0:04443/udp`` becomes
        ``4443:4443/udp``: Docker Compose gets only plain port numbers.

        Args:
            v: The configured port mappings.

        Returns:
            The port mappings, each with its port numbers written as plain
            integers.

        Raises:
            ValueError: When a mapping holds whitespace (a space, a newline),
                is not ``HOST:CONTAINER``, its suffix is not ``/udp`` or
                ``/tcp``, or a port is not a number in 1-65535.
        """
        mappings = []
        for port_mapping in v:
            host_port, container_port, _ = read_port_mapping(port_mapping)
            # read_port_mapping refused any suffix but /udp or /tcp.
            _, slash, protocol = port_mapping.partition("/")
            mappings.append(f"{host_port}:{container_port}{slash}{protocol}")

        return mappings

    @field_validator("working_directory")
    @classmethod
    def refuse_a_relative_working_directory(cls, v: Optional[str]) -> Optional[str]:
        """Return the working directory stripped; refuse one that is not absolute.

        The value becomes the run's working directory, and under Docker Compose
        the container's working_dir, a path in the container. A blank value
        ('' or only spaces, as a form's empty text field gives) means the
        field is not set: it loads as None. A service config does not know its
        network environment, so the rule holds under every one.

        Args:
            v: The configured working directory.

        Returns:
            The working directory without surrounding spaces, or None when it
            is unset or blank.

        Raises:
            ValueError: When the stripped value does not start with '/'.
        """
        if v is None or not v.strip():
            return None
        stripped = v.strip()
        if not stripped.startswith("/"):
            raise ValueError(
                f"working_directory {stripped!r} is not an absolute path in the "
                "container: write a path starting with '/' (checked under every "
                "network environment)"
            )
        return stripped

    @field_validator("volumes")
    @classmethod
    def refuse_named_volumes(cls, v: List[str], info: ValidationInfo) -> List[str]:
        """Refuse a mount whose host part or container path is not a path.

        A braced variable holding a ':' (such as ${VAR:-default}) is refused
        first: PANTHER's checks read a volume's parts at its first ':', so they
        cannot read such a volume. A $VAR or ${VAR} variable loads as written,
        for Docker Compose to expand at deploy. The container path (the entry
        itself when it holds no ':', otherwise the part after the first ':' up
        to any ':mode') must start with '/'. Docker Compose reads a host part
        that does not start with '/', '.', '~' or '$' as a named volume, which
        the file must declare at its top level; the compose file PANTHER
        renders declares only its own. Then a mount onto a path already
        mounted is refused (see _refuse_a_volume_onto_a_mounted_path); at load
        /opt/certs is left to the generate_new_certificates check, which runs
        after this one. Last, a volume whose container path is followed by
        anything but one mode is refused (see
        _refuse_a_volume_mode_docker_compose_does_not_know). A field validator,
        not a model validator, so that a refused assignment leaves the old
        value in place.

        Args:
            v: The configured mounts.
            info: The other fields validated so far; on an assignment, the
                config's current values.

        Returns:
            The mounts, unchanged.

        Raises:
            ValueError: When a mount holds a braced variable with a ':', its
                container path does not start with '/', its host part names a
                volume, not a path, its container path is already mounted, or
                its mode is empty, unknown to Docker Compose or followed by
                another part.
        """
        for volume in v:
            if _BRACED_VARIABLE_WITH_A_COLON.search(volume):
                raise ValueError(
                    f"volume {volume!r} holds an environment variable with a ':' "
                    "inside its braces, which PANTHER cannot read: write the "
                    "path, or a plain $VAR or ${VAR}"
                )
            target = _container_path(volume)
            if not target.startswith("/"):
                raise ValueError(
                    f"volume {volume!r} mounts onto {target!r}, which is not an "
                    "absolute path in the container (checked under every network "
                    "environment)"
                )
            host, separator, _ = volume.partition(":")
            if separator and not host.startswith(("/", ".", "~", "$")):
                raise ValueError(
                    f"volume {volume!r} names a named volume {host!r}, which "
                    "PANTHER's compose file does not declare: write a host path "
                    "starting with '/', '.' or '~'"
                )
        _refuse_a_volume_onto_a_mounted_path(
            v, info.data.get("generate_new_certificates", False)
        )
        for volume in v:
            _refuse_a_volume_mode_docker_compose_does_not_know(volume)
        return v

    @field_validator("generate_new_certificates")
    @classmethod
    def refuse_certificates_over_a_volume(cls, v: bool, info: ValidationInfo) -> bool:
        """Refuse generating certificates when a volume mounts onto /opt/certs.

        The volumes are validated first, so at load they are in ``info.data``
        when they loaded; on an assignment it holds the current ones.

        Args:
            v: Whether the service sets generate_new_certificates.
            info: The other fields validated so far.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: When the value is true and a volume's container path
                is /opt/certs.
        """
        if v:
            _refuse_a_volume_onto_a_mounted_path(info.data.get("volumes", []), True)
        return v

    @field_validator("secondary_endpoints")
    @classmethod
    def refuse_a_secondary_endpoint_that_is_not_ipv4(
        cls, v: Dict[str, str]
    ) -> Dict[str, str]:
        """Refuse a secondary endpoint whose address is not an IPv4 address.

        Under Docker Compose the compose template writes the address as the
        service's ipv4_address on the auxiliary network, and the network
        resolver reads it with ``ipaddress.IPv4Address``. A value that call
        refuses (a host name, an IPv6 address, an address with a prefix
        length, an empty value) is refused here, at load, rather than when
        the run is deployed. An empty mapping loads. The value is kept as
        written, a string.

        Args:
            v: The configured endpoints, each name mapped to its address.

        Returns:
            The endpoints, unchanged.

        Raises:
            ValueError: When an endpoint's address is not an IPv4 address,
                naming the endpoint and the address.
        """
        for name, address in v.items():
            try:
                ipaddress.IPv4Address(address)
            except ValueError:
                raise ValueError(
                    f"secondary_endpoints entry {name!r} holds {address!r}, which "
                    "is not an IPv4 address: write one such as 10.0.0.2 (checked "
                    "under every network environment)"
                ) from None
        return v

    def prepare_replay(self, number: int) -> None:
        """Set what makes one replay of a test differ from the others.

        ``TestConfig.replays`` calls it on the service of each copy it makes,
        so it may change this service: the replay runs with what it holds then,
        and the replay's ``test_config.yaml`` saves that. A plugin's class whose
        program draws random values gives each replay its own seed here. By
        default, nothing differs.

        Args:
            number: The replay's number, from 1.
        """

    def add_port_mapping(
        self,
        host_port: int,
        container_port: int,
        transport: Optional[str] = None,
    ) -> None:
        """Add a port mapping.

        Each port is read as :meth:`validate_ports` reads one, through
        ``validate_integer_field``: numeric text and a whole float are added
        as plain integers, so ``"4443.0"`` is added as ``4443``. The mapping
        ends in ``/udp`` when ``transport`` is ``"udp"``. Any other transport
        leaves it bare, which Docker Compose publishes as TCP.

        Args:
            host_port: Host port number
            container_port: Container port number
            transport: The protocol's transport, such as ``"udp"`` or
                ``"tcp"``; ``None`` when it is not known

        Raises:
            ValueError: When a port is not a whole number (True or False,
                text that is not a number and a float with a fractional part
                included), naming ``host_port`` or ``container_port``, or is
                outside 1-65535
        """
        from ..components.field_coercion import validate_integer_field

        host_port = validate_integer_field(host_port, "host_port")
        container_port = validate_integer_field(container_port, "container_port")
        if not (1 <= host_port <= 65535) or not (1 <= container_port <= 65535):
            raise ValueError(
                f"Port numbers must be 1-65535, got {host_port}:{container_port}"
            )
        suffix = "/udp" if transport == "udp" else ""
        self.ports.append(f"{host_port}:{container_port}{suffix}")

    def role_dependencies(self) -> List[str]:
        """Return the services this service's protocol role makes it depend on.

        A client depends on its protocol target. A server or a peer depends on
        none: a target it sets names only its peer.

        Returns:
            The client's protocol target as a one-name list, else an empty list.
        """
        target = self.protocol.target
        if self.protocol.role == ProtocolRole.CLIENT and target:
            return [target]
        return []

    def to_docker_service(self) -> Dict[str, Any]:
        """Return the Docker Compose service keys this service's config sets.

        The image is not among them: the compose template computes it from
        the service's build. The Docker Compose environment merges the
        ``restart`` and ``depends_on`` keys into each rendered service. The
        rendered ``depends_on`` is the declared list followed by each name of
        ``role_dependencies`` it does not hold, so Docker Compose starts a
        client after its target; ``depends_on`` itself stays as declared.

        Returns:
            Docker Compose service dictionary
        """
        # BaseConfig has use_enum_values=True, so a configured restart_policy is
        # stored as its string value, while the default stays RestartPolicy.NO.
        restart_val = (
            self.restart_policy.value
            if isinstance(self.restart_policy, RestartPolicy)
            else self.restart_policy
        )

        service = {
            "environment": self.environment.copy(),
            "restart": restart_val,
        }

        if self.ports:
            service["ports"] = self.ports

        depends_on = [
            *self.depends_on,
            *(name for name in self.role_dependencies() if name not in self.depends_on),
        ]
        if depends_on:
            service["depends_on"] = depends_on

        return service

    def ensure_server_has_ports(
        self,
        port_registry: Optional[Dict[int, str]] = None,
        owner: Optional[str] = None,
    ) -> Optional[int]:
        """Give a service with no port mappings its protocol's default port.

        A server gets its protocol class's server port, moved past every port
        already in ``port_registry``. A client gets the class's client port
        only when it is above 0 (0 means an ephemeral port, so no mapping). A
        peer, a service that already has mappings and a protocol with no
        registered class are left unchanged. The port is mapped to itself
        through :meth:`add_port_mapping` and recorded in ``port_registry``.

        The default mapping takes the protocol class's transport: it ends in
        ``/udp`` for a UDP protocol (QUIC and MiniP), and it has no suffix for
        a TCP one (BGP), which Compose publishes as TCP. A mapping written in
        the config keeps the suffix it was written with: only the per-IUT
        QUIC examples (lsquic, mvfst, quant and quiche) write
        ``4443:4443/udp``; the other QUIC examples write a bare
        ``4443:4443``, which is TCP. Containers on the compose network reach
        each other without publishing.

        Args:
            port_registry: Host ports already taken in this test, written by
                hand or assigned, mapped to the service that holds each;
                updated in place
            owner: Name recorded for the assigned port in ``port_registry``

        Returns:
            The assigned port, or ``None`` if no port was assigned
        """
        if self.ports:
            return None
        is_client = self.protocol.role == ProtocolRole.CLIENT
        if not (self.protocol.requires_server_port() or is_client):
            return None

        port = self.protocol.get_default_port()
        if not port:
            return None

        if port_registry is not None:
            port = _find_next_available_port(port, port_registry)
        self.add_port_mapping(port, port, self.protocol.get_transport())
        if port_registry is not None:
            port_registry[port] = owner
        return port


def read_port_mapping(port_mapping: str) -> Tuple[int, int, str]:
    """Read a port mapping as the service model accepts it.

    :meth:`ServiceConfig.validate_ports` reads each mapping with it, and so
    does the validating loader's early port check, so the rule lives here
    only. The mapping holds no whitespace, has two sides split by one ``:``,
    and its container side may end in ``/udp`` or ``/tcp``, as in Docker
    Compose's ports list. Each port number goes through
    ``validate_integer_field`` and must be in 1-65535.

    Args:
        port_mapping: A ``HOST:CONTAINER[/udp|/tcp]`` mapping, as configured.

    Returns:
        The host port, the container port, and ``"udp"`` for a ``/udp``
        mapping, else ``"tcp"`` (Docker Compose publishes TCP when no protocol
        is named).

    Raises:
        ValueError: When the mapping holds whitespace (a space, a newline), is
            not ``HOST:CONTAINER``, its suffix is not ``/udp`` or ``/tcp``, or
            a port is not a number in 1-65535 (a decimal string too large for
            a float, such as ``1.0e999``, included).
    """
    if any(char.isspace() for char in port_mapping):
        raise ValueError(
            f"Port mapping {port_mapping!r} holds whitespace: "
            "write it as HOST:CONTAINER[/udp|/tcp] with none"
        )
    if ":" not in port_mapping:
        raise ValueError(f"Invalid port mapping format: {port_mapping}")

    parts = port_mapping.split(":")
    if len(parts) != 2:
        raise ValueError(f"Port mapping must be host:container format: {port_mapping}")

    container_side, slash, protocol = parts[1].partition("/")
    if slash and protocol not in ("udp", "tcp"):
        raise ValueError(
            f"Invalid port protocol {protocol!r} in {port_mapping}: "
            "the container port takes only /udp or /tcp"
        )

    try:
        # Use universal validator to handle decimal strings
        from ..components.field_coercion import validate_integer_field

        host_port = validate_integer_field(parts[0], f"host_port in {port_mapping}")
        container_port = validate_integer_field(
            container_side, f"container_port in {port_mapping}"
        )

        if not (1 <= host_port <= 65535):
            raise ValueError(f"Invalid host port: {host_port}")
        if not (1 <= container_port <= 65535):
            raise ValueError(f"Invalid container port: {container_port}")
    except ValueError as e:
        raise ValueError(f"Invalid port numbers in {port_mapping}: {e}") from e

    return host_port, container_port, "udp" if protocol == "udp" else "tcp"


def host_port_and_protocol(port_mapping: str) -> Tuple[int, str]:
    """Return a port mapping's host port and the protocol it publishes.

    The host side is read as :func:`read_port_mapping` reads it, through
    ``validate_integer_field``, so a mapping that loads is one this function
    reads. It reads a mapping the service model accepted, for the business
    rule and the Docker Compose port manager, and checks neither the suffix,
    the container side nor the range.

    Args:
        port_mapping: A ``HOST:CONTAINER`` mapping, whose container side may
            end in ``/udp`` or ``/tcp``.

    Returns:
        The host port and ``"udp"`` for a ``/udp`` mapping, else ``"tcp"``
        (Docker Compose publishes TCP when no protocol is named).

    Raises:
        ValueError: When the host side, once its surrounding whitespace is
            dropped, is not a whole number in ASCII (digits, or a decimal such
            as 4443.0 or 1.5e3), or is too long or too large to read.
    """
    from ..components.field_coercion import validate_integer_field

    host_side, _, container_side = port_mapping.partition(":")
    protocol = container_side.partition("/")[2]
    host_port = validate_integer_field(host_side, f"host_port in {port_mapping}")
    return host_port, "udp" if protocol == "udp" else "tcp"


def _find_next_available_port(base_port: int, port_registry: Dict[int, str]) -> int:
    """Return the first port at or above ``base_port`` not in ``port_registry``.

    Args:
        base_port: Starting port number
        port_registry: Registry of allocated ports {port: service_name}

    Returns:
        Next available port number
    """
    port = base_port
    while port in port_registry:
        port += 1
    return port

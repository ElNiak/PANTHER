"""PANTHER Plugin System.

Modular, extensible testing framework for network protocols using
inheritance-based architecture with decorator-based registration.

Plugin Categories:
    - **Services** -- IUT (Implementation Under Test) protocol
      implementations (QUIC stacks such as picoquic, aioquic, quiche, quinn,
      lsquic, mvfst, quant and quic_go; ping_pong for MiniP; frr_bgp for
      BGP) and testers (panther_ivy formal verification).
    - **Protocols** -- Client-Server (QUIC, MiniP, BGP; HTTP is an empty
      placeholder) and Peer-to-Peer (BitTorrent, also an empty placeholder)
      protocol definitions.
    - **Environments** -- Network topology (docker_compose, shadow_ns,
      localhost_single_container) and Execution environments (gperf_cpu
      and gperf_heap, strace, memcheck and helgrind under Valgrind, gdb,
      and iterations, which repeats a service's command).

Service Inheritance::

    BaseQUICServiceManager           <- shared QUIC parameters and hooks
    +-- PythonQUICServiceManager     <- async/await (aioquic)
    +-- RustQUICServiceManager       <- Cargo integration (quiche, quinn)
    +-- Direct inheritance           <- C/C++/Go (picoquic, mvfst, etc.)

Plugin Registration:
    Plugins use ``@register_plugin()`` for automatic discovery and validation.
    ``PluginManager`` provides thread-safe singleton access, multi-level
    caching, and lifecycle management.

    Discovery: Import -> Discovery -> Validation -> Instantiation -> Runtime.

Directory Layout::

    plugins/
    +-- core/                 # Discovery, factory, decorators and loading utilities
    +-- environments/         # Network and execution environment plugins
    +-- protocols/            # Protocol definitions
    +-- services/             # IUT implementations and tester plugins
    +-- plugin_interface.py   # Base plugin interface
    +-- plugin_manager.py     # Plugin lifecycle management

Plugin Creation CLI:
    PANTHER provides CLI commands for scaffolding new plugins from templates::

        # Create a top-level plugin
        panther create plugin <TYPE> <NAME> [--kind <KIND>] [--protocol <PROTOCOL>]
        # Types: service, environment, protocol; an iut service needs --protocol

        # Create a subplugin within an existing plugin
        panther create subplugin <PLUGIN_TYPE> <PLUGIN_NAME> <SUBPLUGIN_TYPE>
        # e.g.: panther create subplugin service my_protocol iut

        # Create a complete service plugin with all subplugins
        panther create plugin service my_protocol --protocol quic --with-subplugins

        # Launch interactive tutorials for guided development
        panther tutorial run service
        panther tutorial run environment
        panther tutorial run protocol
        panther tutorial interactive

    In development mode (cloned repo), plugins are created in the source tree.
    In production mode (pip-installed), plugins go to ``~/.panther/plugins/``.

Per-Type Directory Structures:
    **Network Environment**::

        plugins/environments/network_environment/your_plugin/
        +-- __init__.py
        +-- your_plugin.py      # Inherits from INetworkEnvironment
        +-- config_schema.py    # Inherits from NetworkEnvironmentConfig

    **Execution Environment**::

        plugins/environments/execution_environment/your_plugin/
        +-- __init__.py
        +-- your_plugin.py      # Inherits from BaseExecutionEnvironment
        +-- config_schema.py    # Pydantic schema

    **Protocol**::

        plugins/protocols/client_server/your_protocol/  # or peer_to_peer/
        +-- __init__.py
        +-- your_protocol.py    # Inherits from ProtocolInterface
        +-- config_schema.py

    **IUT Service**::

        plugins/services/iut/<protocol>/<implementation>/
        +-- __init__.py
        +-- <implementation>.py # Inherits from BaseQUICServiceManager (or similar)
        +-- config_schema.py

    **Tester Service**::

        plugins/services/testers/your_tester/
        +-- __init__.py
        +-- your_tester.py      # Inherits from IServiceManager
        +-- config_schema.py

Reference Implementations:
    Study these existing plugins as examples when building your own:

    - **IUT (C)**: ``services/iut/quic/picoquic/``
    - **IUT (Python)**: ``services/iut/quic/aioquic/``
    - **IUT (Rust)**: ``services/iut/quic/quiche/``
    - **Tester**: ``services/testers/panther_ivy/``
    - **Network env**: ``environments/network_environment/docker_compose/``
    - **Execution env**: ``environments/execution_environment/strace/``
    - **Protocol**: ``protocols/client_server/quic/``
"""

# Define the public API - but use lazy imports to avoid circular dependencies
__all__ = [
    "plugin_interface",
    "plugin_manager",
]

# Protocol plugins are auto-discovered through the plugin system
# No need for explicit imports here


def __getattr__(name):  # pylint: disable=invalid-name
    """Load a public submodule, or the plugin creator, on first access.

    Args:
        name: The attribute looked up on ``panther.plugins``.

    Returns:
        The submodule ``panther.plugins.<name>`` for a name in ``__all__``, or
        ``panther.tools.plugins.plugin_creator`` for ``plugin_creator``.

    Raises:
        AttributeError: For any other name, and for ``plugin_creator`` when
            importing ``panther.tools.plugins`` raises ImportError.
        ImportError: When the submodule named in ``__all__``, or a module it
            imports, fails to import. ``hasattr`` does not catch it. Any
            other exception such an import raises, for either name, reaches
            the caller as it is.
    """
    if name in __all__:
        import importlib  # pylint: disable=import-outside-toplevel

        # import_module, not ``from . import``: a from-import first asks this
        # package for the name, which calls this function again.
        return importlib.import_module(f"{__name__}.{name}")
    elif name == "plugin_creator":
        try:
            from ..tools.plugins import (  # pylint: disable=import-outside-toplevel
                plugin_creator,
            )

            return plugin_creator
        except ImportError as exc:
            # Fallback if tools.plugins doesn't exist or doesn't have plugin_creator
            raise AttributeError(
                f"module '{__name__}' has no attribute '{name}'"
            ) from exc
    else:
        raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


def __dir__():
    """List the package's names, the two submodules included before either loads.

    ``dir()`` lists both submodules of ``__all__`` without loading either; the
    ``plugin_creator`` alias is not listed. Introspection that reads each
    listed name, such as ``inspect.getmembers`` or ``help()``, then loads both
    through ``__getattr__``, so an ImportError from a submodule reaches it.

    Returns:
        The sorted names of the package's globals and of ``__all__``.
    """
    return sorted(set(globals()) | set(__all__))

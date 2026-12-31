"""Service plugins for protocol implementations and verification tools.

Provides the service manager abstraction used by all IUT (Implementation
Under Test) and tester plugins. Each service manager controls command
generation, Docker builds, lifecycle events, and structured logging for
a single implementation.

Service Hierarchy:
    ```
    IServiceManager                      ← abstract contract (an IPlugin)
    ├── IImplementationManager           ← IUT contract
    │   ├── BaseQUICServiceManager       ← shared QUIC parameters and hooks
    │   │   ├── PythonQUICServiceManager ← python -m <module> (aioquic)
    │   │   ├── RustQUICServiceManager   ← cargo binary       (quiche, quinn)
    │   │   └── direct subclasses        ← C / C++ / Go (picoquic, mvfst, …)
    │   └── IUTServiceManagerMixin       ← also a base of the C / C++ / Go managers
    │       ├── FrrBgpServiceManager     ← FRRouting BGP-4 (frr_bgp)
    │       └── PingPongServiceManager   ← minip (ping_pong)
    ├── ITesterManager                   ← tester contract
    │   └── TesterServiceManagerMixin
    │       └── PantherIvyServiceManager ← panther_ivy
    ├── BaseMinipServiceManager          ← no subclass
    └── BaseHTTPServiceManager           ← unused scaffold, no subclass
    ```

    Only classes that are service managers are drawn; other bases, such as
    the Docker, event and error-handling mixins, are left out.

Service Types:
    - **IUT** – Protocol implementations to evaluate, organised by protocol
      (iut/quic/, iut/minip/, iut/bgp/). iut/bgp/ holds frr_bgp, the
      FRRouting BGP-4 service manager. iut/http/ is an empty scaffold: no
      HTTP IUT exists yet (see `BaseHTTPServiceManager` in
      `panther.plugins.services.base.http_service_base`).
    - **Testers** – Validation and formal-verification tools
      (currently: panther_ivy).

Interface Contract:
    Every service manager is an `IPlugin`: it inherits `initialize(config)`
    and `get_supported_events()`. A concrete service manager must have a
    concrete `handle_event(event)`, which `IPlugin` leaves abstract (the IUT
    service managers get it from `ServiceManagerEventMixin`). `IServiceManager`
    adds, among others, `stop()` and the command hooks
    `generate_pre_compile_commands()`, `generate_compile_commands()`,
    `generate_post_compile_commands()`, `generate_pre_run_commands()`,
    `generate_run_command()` and `generate_post_run_commands()`.
    Under Docker Compose a pre-compile to post-run command of one line runs
    in a bash of its own, so it does not see a variable or a function that
    the start script does not export: a command that is only such a variable
    runs nothing and passes. The start script's own shell runs a loop, an
    `if`, a `case`, a `select`, a function's definition, a command marked as
    an environment assignment and, when critical, a function's name. Keep a
    `$(...)` placeholder out of single quotes: there only a
    `$(resolve_hostname NAME FORMAT)` with plain words is replaced, and not
    in every kind of command.
"""

from panther.plugins.services.service_manager_mixin import (
    validate_cmd,
    validate_structure,
)
from panther.plugins.services.services_interface import (
    IServiceManager,
    quote_shell,
    quote_yaml,
)

__all__ = [
    "IServiceManager",
    "quote_shell",
    "quote_yaml",
    "validate_cmd",
    "validate_structure",
]

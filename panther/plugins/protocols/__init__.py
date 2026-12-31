"""Protocol plugins for the PANTHER network testing framework.

Provides protocol-specific implementations for network protocol testing
and validation. Each protocol plugin registers its metadata with
`@register_protocol()`, and a configuration schema only where it has one;
version-specific settings live with each implementation.

Protocol Categories:
    - **client_server** – QUIC, MiniP, BGP (traditional client-server); HTTP
      is an empty placeholder
    - **peer_to_peer** – BitTorrent (peer-to-peer), an empty placeholder: no
      protocol is registered yet

Design Principles:
    1. **Protocol Agnostic** – core framework never hard-codes protocol logic.
    2. **Version Management** – multiple RFCs / drafts per protocol.
    3. **Configuration Driven** – all behaviour controlled via YAML + schemas.
    4. **Extensible** – new protocols added via `@register_protocol()`.
    5. **Testing Focused** – conformance, performance, and interoperability
       scenario categories.

Key Components:
    - `IProtocolManager` – base class providing `validate_config()`,
      `load_config()` and a `handle_event()` that does nothing by
      itself; each protocol class adds `get_default_server_port()`,
      `get_default_client_port()` and `get_transport()` (`"udp"` or
      `"tcp"`, which a service's default port mapping takes).
    - Protocol decorators – metadata registration for discovery
      (name, type, versions, capabilities, config_schema).
    - Version management – e.g. QUIC rfc9000, draft29, draft27,
      draft27-vuln1, draft27-vuln2.

Test Scenario Categories:
    - **Conformance** – handshake, data transfer, error handling, termination
    - **Performance** – throughput, latency, setup time, resource usage
    - **Interoperability** – version negotiation, extension support, recovery

Example:
    ```python
    from panther.plugins.protocols.client_server.quic import QUICProtocol
    protocol = QUICProtocol()
    config = protocol.load_config()
    port = QUICProtocol.get_default_server_port()
    ```
"""

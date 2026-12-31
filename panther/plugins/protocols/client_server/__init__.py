"""Client-server protocol plugins.

Contains protocol definitions for traditional client-server architectures:

- **quic** – QUIC transport protocol (RFC 9000 and draft versions)
- **http** – an empty placeholder: no protocol manager and no configuration
  schema yet
- **minip** – Minimal Interoperability Protocol for testing infrastructure
- **bgp** – BGP-4 path-vector routing protocol (RFC 4271)

quic, minip and bgp each register a protocol manager with
`@register_protocol()`, whose arguments carry its metadata (quic and bgp
also pass a `config_schema` mapping there); http registers nothing.
"""

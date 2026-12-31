"""Implementation Under Test (IUT) service plugins.

Contains service managers for protocol implementations that PANTHER
builds, deploys, and tests. Organised by protocol:

- **quic/** -- 9 QUIC stack wrappers (picoquic, aioquic, quiche, ...)
- **http/** -- empty scaffold: no HTTP IUT exists yet (see
  ``BaseHTTPServiceManager`` in
  ``panther.plugins.services.base.http_service_base``)
- **minip/** -- Minimal Interoperability Protocol implementations
- **bgp/** -- the FRRouting BGP-4 service manager (``frr_bgp/``)

Each IUT plugin registers via ``@register_plugin()`` and provides
a service manager class plus a ``config_schema.py``.

Creating a New IUT Plugin:
    Directory structure::

        plugins/services/iut/<protocol>/<implementation>/
        +-- __init__.py
        +-- <implementation>.py # Service manager class
        +-- config_schema.py    # Pydantic configuration schema

    Choose a base class by implementation language:

    - **Python** (async/await): ``PythonQUICServiceManager`` (see ``aioquic/``)
    - **Rust** (Cargo): ``RustQUICServiceManager`` (see ``quiche/``, ``quinn/``)
    - **C / C++ / Go**: ``BaseQUICServiceManager`` directly (see ``picoquic/``,
      ``mvfst/``, ``quic_go/``)

    None of these base classes defines ``handle_event``, which ``IPlugin``
    leaves abstract, so a plugin that subclasses one alone raises
    ``TypeError`` when instantiated. Mix in
    ``panther.plugins.services.iut.iut_event_mixin.IUTManagerEventMixin`` and
    list it before the base class, as every IUT plugin does; listed right
    after a lone base class, the abstract ``handle_event`` still comes first
    in the method resolution order. Every QUIC plugin also lists
    ``IUTServiceManagerMixin`` and ``ServiceManagerDockerMixin`` ahead of
    ``IUTManagerEventMixin``. The Docker mixin gives the manager its
    ``prepare()``, which builds or finds the service's image; preparing a
    service whose manager has no ``prepare()`` is refused.

    Reference implementations: ``quic/picoquic/``, ``quic/aioquic/``, ``quic/quiche/``.
"""

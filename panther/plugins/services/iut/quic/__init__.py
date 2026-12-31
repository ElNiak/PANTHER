"""QUIC IUT service plugins.

Each sub-package wraps a third-party QUIC stack so that PANTHER
can build, deploy, and test it uniformly. BaseQUICServiceManager
declares the role hooks and the binary hook; it and the
language-specific base classes provide common parameter extraction,
and mixins add Docker integration and event emission. The base
classes build no run command.

Inheritance Architecture:
    ```
    BaseQUICServiceManager               ← core QUIC functionality
    ├── PythonQUICServiceManager          ← python -m <module>, PYTHONPATH env builder
    │   └── aioquic
    ├── RustQUICServiceManager            ← cargo binary, RUST_LOG/RUST_BACKTRACE env
    │   ├── quiche
    │   └── quinn
    └── (direct subclasses)               ← C / C++ / Go implementations
        ├── picoquic
        ├── picoquic_shadow   (Shadow NS)
        ├── lsquic
        ├── mvfst
        ├── quant
        └── quic_go
    ```

Manager Hooks:
    BaseQUICServiceManager declares the first four hooks below without
    providing them; the Rust and Python bases declare their own binary
    hook and provide `_get_binary_name()`.
    Concrete implementations implement
    `_get_implementation_name()`, `_get_server_specific_args()`,
    `_get_client_specific_args()` and a binary hook: `_get_binary_name()`
    for a direct subclass, `_get_cargo_bin_name()` under the Rust base
    and `_get_python_module()` under the Python base, from which those
    bases build `_get_binary_name()` unless the manager overrides it, as
    aioquic does.
    The base classes build no run command: a manager renders its own
    in `generate_run_command()`, which returns a dict and may call the
    role hooks. A manager without one gets `ServiceManagerMixin`'s
    placeholder when `ServiceManagerMixin` comes before `IServiceManager`
    in its MRO, as it does under the IUT or tester mixins, and
    `IServiceManager`'s empty command otherwise. The placeholder starts
    its `_get_binary_path()` (the binary name, joined to its working_dir
    when one is set) with no arguments and calls no role hook.

Implementation Selection:
    - **Basic testing** – picoquic, aioquic
    - **Performance** – quiche, lsquic, mvfst
    - **Advanced research** – quinn, quic-go, quant
    - **Deterministic replay** – picoquic_shadow (Shadow NS)

Common Features:
    RFC 9000 compliance, TLS 1.3, connection migration, 0-RTT,
    flow control, loss recovery.
"""

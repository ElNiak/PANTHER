# PANTHER Workflows Documentation

## Overview

PANTHER (Protocol Analysis and Testing Harness for Extensible Research) is a comprehensive testing framework for protocol implementations, particularly network protocols like QUIC. This document covers the core architecture and execution model.

> [!NOTE]
> "Audience"
> For getting started, see the [Quick Start Guide](QUICK_START.md). This document is for developers and contributors who need to understand internal architecture.

## Architecture Overview

PANTHER follows a modular, plugin-based architecture:

- **Experiment Manager**: Orchestrates the testing workflow
- **Plugin System**: Manages loading and instantiation of components
- **Service Managers**: Handle protocol implementations (IUT) and testers
- **Environment Plugins**: Manage network and execution environments
- **Event System**: Typed events with observer-based monitoring
- **Command Processor**: Structured command generation with validation
- **Configuration System**: OmegaConf + Pydantic hybrid configuration

## Four-Phase Execution Model

### Phase 1: Initialization

```mermaid
graph TD
    A[Start Experiment] --> B[Load Global Config]
    B --> C[Initialize Experiment Manager]
    C --> D[Load Plugin Directory]
    D --> E[Initialize Plugin Loader]
    E --> F[Load Experiment Config]
    F --> G[Validate Configuration]
    G --> H[Initialize Test Cases]
```

1. **Global Configuration Loading**: Load system-wide settings
2. **Experiment Manager Creation**: Initialize with global config
3. **Plugin Directory Setup**: Prepare plugin loading infrastructure
4. **Experiment Configuration**: Load and validate test-specific configs
5. **Test Case Initialization**: Create TestCase objects for each test

PANTHER supports one live experiment per process, from the creation of its experiment manager until that manager's `cleanup()` ends (a `with` block calls it). A second manager created before then logs a warning: it takes over the process's one log file, and closes the recorders (observers) an earlier one left registered. The earlier one's event log, stored events, results and resource samples end there, also when the later one then fails to start. What it still sends is recorded with the later one's once the later one is set up and until it is cleaned up, and nowhere before or after that.

### Phase 2: Plugin Loading and Service Setup

```mermaid
graph TD
    A[Plugin Loading] --> B[Scan Plugin Directory]
    B --> C[Load Protocol Plugins]
    C --> D[Load Base Classes]
    D --> E[Load Implementation Plugins]
    E --> F[Inherit from Base Classes]
    F --> G[Create Service Managers]
    G --> H[Initialize Event Emitters]
    H --> I[Generate Commands via Command Processor]
```

Service managers inherit from specialized base classes (e.g., `BaseQUICServiceManager`) that provide common functionality: shared QUIC parameters and hooks.

### Phase 3: Environment Setup and Deployment

```mermaid
graph TD
    A[Environment Setup] --> B[Select Network Environment]
    B --> C[Configure Docker Compose/Localhost/Shadow]
    C --> D[Generate Service Configurations]
    D --> E[Build Container Images]
    E --> F[Deploy Services]
    F --> G[Setup Monitoring]
```

The Docker Compose environment generates `docker-compose.yml` with service definitions, volume mappings, network configuration, and rendered Jinja2 command templates.

### Phase 4: Test Execution

```mermaid
graph TD
    A[Test Execution] --> B[Start Services]
    B --> C[Execute Pre-run Commands]
    C --> D[Run Main Test Commands]
    D --> E[Monitor Execution]
    E --> F[Execute Post-run Commands]
    F --> G[Collect Results]
    G --> H[Teardown Environment]
```

## Plugin System Architecture

### Plugin Types

1. **Service Plugins** (`panther/plugins/services/`): IUT implementations and testers
2. **Environment Plugins** (`panther/plugins/environments/`): Network (Docker Compose, localhost, Shadow) and execution environments (profiling, monitoring)
3. **Protocol Plugins** (`panther/plugins/protocols/`): Protocol-specific configurations

### Inheritance-Based Loading

Implementations inherit from specialized base classes:

```text
BaseQUICServiceManager              # Core QUIC functionality
├── PythonQUICServiceManager       # Python-specific (aioquic)
├── RustQUICServiceManager         # Rust-specific (quiche, quinn)
└── Direct inheritance             # C/Go implementations (picoquic, lsquic)
```

Only implementation-specific methods need overriding. Each shipped QUIC manager renders its own run command in `generate_run_command()`; the base classes give parameter extraction, `BaseQUICServiceManager` declares the role hooks and the binary hook `_get_binary_name()`, and the Rust and Python bases build `_get_binary_name()` from `_get_cargo_bin_name()` and `_get_python_module()` unless the manager overrides it, as aioquic does. The mixins add event emission, Docker integration, and error handling. A QUIC manager without its own `generate_run_command()` (no shipped one) gets `ServiceManagerMixin`'s placeholder when `ServiceManagerMixin` comes before `IServiceManager` in its MRO, as it does under the IUT or tester mixins, and `IServiceManager`'s empty command otherwise; the placeholder starts the binary its `_get_binary_path()` returns, with no arguments.

## Event-Driven Architecture

PANTHER uses a typed event system where each component emits structured events processed by specialized observers.

```mermaid
sequenceDiagram
    participant EM as Experiment Manager
    participant SM as Service Manager
    participant ENV as Environment
    participant OBS as Observers

    EM->>OBS: ExperimentStartEvent
    EM->>SM: Initialize Services
    SM->>OBS: ServiceInitializationEvent
    EM->>ENV: Setup Environment
    ENV->>OBS: EnvironmentSetupEvent

    SM->>OBS: CommandGenerationEvent
    ENV->>OBS: ContainerBuildEvent
    SM->>OBS: ServiceStartEvent

    loop Test Execution
        SM->>OBS: ServiceStatusChangeEvent
        ENV->>OBS: MetricsUpdateEvent
    end

    SM->>OBS: ServiceStopEvent
    ENV->>OBS: EnvironmentTeardownEvent
    EM->>OBS: ExperimentCompleteEvent
```

### Observer Types

| Observer | Purpose |
|----------|---------|
| **Logger** | Structured logging with entity-specific formatting |
| **Experiment** | Lifecycle tracking, timing, state management |
| **Metrics** | System/application metrics, resource monitoring |
| **Storage** | Event persistence, result collection |
| **GUI** | Real-time visualization and dashboards |

### Event Categories

- **Experiment**: Start, Complete, Error, StateChange
- **Service**: Initialization, Start, StatusChange, Error, Stop
- **Environment**: Setup, ContainerBuild, NetworkConfig, Teardown
- **Test**: Start, Step, Complete, Failure
- **Plugin**: Load, Initialization, Error
- **Command**: Generation, Execution, Completion

## Service Management

Each implementation provides a service manager implementing:

- `prepare()`: Build Docker images and setup requirements
- `generate_deployment_commands()`: Render Jinja2 templates with runtime parameters
- `generate_run_command()`: Build execution commands via Command Processor
- Pre/post-run command generation for setup and cleanup

The Command Processor provides structured `ShellCommand` objects with validation, proper escaping, timeout management, and event integration.

## Network Environments

| Environment | Use Case |
|-------------|----------|
| **Docker Compose** | Container orchestration with inter-service networking |
| **Localhost** | All services in one container, with a network of its own, for local testing |
| **Shadow NS** | Network simulation with bandwidth/latency control |

Docker Compose handles service coordination (Ivy tester synchronization), volume management (logs, certificates, shared data), and automatic packet capture via tshark.

## Result Collection

Experiments produce:
- Service execution logs
- Packet captures (`.pcap`)
- Performance metrics
- JSON and Markdown experiment reports (auto-generated)

Reports are stored in `outputs/<date>_<time>/` and provide immediate insights into pass/fail status and failure analysis. A report shows the whole error of a failed test, or the start and the end of one above 12000 characters, so it can hold a password that the error quotes: read it before you share it.

## Configuration

PANTHER uses hierarchical configuration with OmegaConf:

1. **Global**: System-wide settings (logging, paths, Docker)
2. **Experiment**: Test definitions and orchestration
3. **Service**: Implementation and protocol settings
4. **Runtime**: Dynamic parameters resolved at execution

See the `panther.config` module docstring for architecture details.

## Troubleshooting

| Issue | Check |
|-------|-------|
| Plugin loading failures | Directory structure, class naming, proper inheritance |
| Container build failures | Dockerfile syntax, dependency availability |
| Service communication | Network config, port availability, firewall |
| Test execution failures | Timeout settings, service dependencies, error logs |

Enable verbose logging with `logging.level: DEBUG` in your config. Use `panther plugins list` to verify plugin discovery.

# PANTHER — Protocol Analysis and Testing Harness for Extensible Research

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.10819552.svg)](https://doi.org/10.5281/zenodo.10819552)
[![CI](https://github.com/ElNiak/PANTHER/actions/workflows/ci.yml/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/ci.yml)
[![PR Validation](https://github.com/ElNiak/PANTHER/actions/workflows/pr-validation.yml/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/pr-validation.yml)
[![Packaging](https://github.com/ElNiak/PANTHER/actions/workflows/packaging.yml/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/packaging.yml)
[![mkdocs](https://github.com/ElNiak/PANTHER/actions/workflows/pr-generate-docs.yaml/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/pr-generate-docs.yaml)
[![pages-build-deployment](https://github.com/ElNiak/PANTHER/actions/workflows/pages/pages-build-deployment/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/pages/pages-build-deployment)
[![pypi](https://github.com/ElNiak/PANTHER/actions/workflows/python-publish.yml/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/python-publish.yml)
[![pytest](https://github.com/ElNiak/PANTHER/actions/workflows/unittests_codecov.yml/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/unittests_codecov.yml)
[![pre-commit](https://github.com/ElNiak/PANTHER/actions/workflows/pre-commit.yml/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/pre-commit.yml)
[![CodeQL](https://github.com/ElNiak/PANTHER/actions/workflows/codeql.yml/badge.svg)](https://github.com/ElNiak/PANTHER/actions/workflows/codeql.yml)
[![Codacy Badge](https://app.codacy.com/project/badge/Grade/c8043e5320934d49a688e173db5a331d)](https://app.codacy.com/gh/ElNiak/PANTHER/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade)

![Python](https://img.shields.io/badge/python-3670A0?style=for-the-badge&logo=python&logoColor=ffdd54) ![Docker](https://img.shields.io/badge/docker-%230db7ed.svg?style=for-the-badge&logo=docker&logoColor=white) ![C++](https://img.shields.io/badge/c++-%2300599C.svg?style=for-the-badge&logo=c%2B%2B&logoColor=white) ![Debian](https://img.shields.io/badge/Debian-D70A53?style=for-the-badge&logo=debian&logoColor=white)

PANTHER is a **plugin‑based, research‑grade test harness** that lets you design, reproduce, and analyse complex **network‑protocol experiments** without hand‑rolling scripts or bespoke infrastructure.


> [!NOTE]
>  "What PANTHER Solves"
>    - **Protocol Validation**: Test QUIC or custom protocol implementations under failure, jitter, or adverse timing
>    - **Performance Profiling**: Analyze CPU, heap, and syscall characteristics across different builds or OS kernels
>    - **Formal Verification**: Run conformance checks (Ivy) in deterministic network simulation (Shadow)

**Core characteristics:**

▸ **Reproducible:** every experiment is defined in a single YAML file and executed in an isolated container environment.

▸ **Extensible:** a plugin system adds new protocols, services, profilers, or network back‑ends with minimal boilerplate.

▸ **Multi‑audience:** useful to academic researchers, industrial developers, security analysts, SRE teams, and educators.

---

> [!NOTE]
> **Status: beta.** Commands and settings can still change, and some unused or unfinished code remains.

> [!NOTE]
> **ARM machines, such as a Mac with Apple silicon:** support is incomplete. With Docker Buildx, PANTHER builds
> `linux/amd64` images there by default, which Docker runs under emulation. With `docker.target_platform: linux/arm64`
> it builds native images; some tools do not support that. The Ivy tester then needs `z3_source: pip` in its
> `implementation` block, because the Z3 it builds by default crashes on ARM.

---

## 🔄 Quick Workflow Overview

PANTHER experiments follow a **4-phase execution model**:

### Phase 1: Initialization

* Load configurations and validate experiment setup
* Initialize plugin system and service managers
* Create test case instances

### Phase 2: Plugin Loading & Service Setup

* Discover and load protocol/implementation plugins
* Create service managers for each IUT (Implementation Under Test)
* Generate deployment and execution commands

### Phase 3: Environment Deployment

* Setup network environment (Docker Compose, localhost, or Shadow NS)
* Build container images for protocol implementations
* Deploy services with proper networking and monitoring

### Phase 4: Test Execution

* Start services and execute test scenarios
* Monitor execution with automatic packet capture
* Collect results, logs, and performance metrics
* Teardown environment and generate reports

**Key Features:**

* **Reproducible**: Every experiment defined in single YAML configuration
* **Containerized**: Isolated execution environments with Docker
* **Event-driven**: Real-time monitoring and coordination
* **Extensible**: Plugin architecture for new protocols and environments

For detailed workflow documentation, see [workflow.md](workflow.md).

---

## System Requirements

| Component | Minimum | Notes |
|-----------|---------|-------|
| Python    | 3.10    | Use `venv` for isolation for main functionality. The separate tools for writing Ivy models (language server, Claude Code plugin, VS Code extension) need 3.11. |
| Docker    | 27.x    | Required for all orchestration modes. Buildx builds need Docker Buildx 0.17.0 or later, since PANTHER passes `docker buildx build --debug`. |
| Docker Compose | v2.x     | Bundled with Docker Desktop; may need separate install on Linux |

`pyproject.toml` is the source of truth for all Python dependencies.

---

## 📑 Table of Contents

### Getting Started

1. [Installation Guide](INSTALL.md) — the examples and the Ivy tester need a clone, installed in editable mode
2. [Quick Start](QUICK_START.md)
3. [Configuration](panther/config/__init__.py) — module docstring
4. [Workflows](workflow.md)
5. [Core](panther/core/__init__.py) — module docstring

### System Features

6. [Configuration Management](panther/config/__init__.py) — validation, auto-fixing, protocol-aware port management
7. [Core Architecture](panther/core/__init__.py) — experiment orchestration, fast-fail system, reporting

### Plugins

PANTHER's extensible plugin architecture enables seamless integration of new protocols, implementations, testing frameworks, and environments.

**Core Plugin Categories:**

8. [Overview](panther/plugins/__init__.py) — architecture and design patterns (module docstring)
9. [Inventory](panther/plugins/plugins_inventory.md) — generated plugin catalog
10. **Environment Plugins** — network simulation and execution environments
    * [Overview](panther/plugins/environments/__init__.py) — environment plugin architecture
    * [Network Environment](panther/plugins/environments/network_environment/__init__.py) — Docker Compose, localhost, Shadow NS
    * [Execution Environment](panther/plugins/environments/execution_environment/__init__.py) — performance profiling and analysis
11. **Protocol Plugins** — protocol definitions and behavioral specifications
    * [Overview](panther/plugins/protocols/__init__.py) — protocol plugin patterns
    * [Client-Server Protocols](panther/plugins/protocols/client_server/__init__.py) — QUIC, MiniP, BGP; HTTP is an empty placeholder
    * [Peer-to-Peer Protocols](panther/plugins/protocols/peer_to_peer/__init__.py) — BitTorrent, an empty placeholder
12. **Service Plugins** — implementation testing and verification services
    * [Overview](panther/plugins/services/__init__.py) — service plugin architecture
    * [Implementation Under Test (IUTs)](panther/plugins/services/iut/__init__.py) — QUIC stacks such as picoquic, aioquic, quiche and quinn; ping_pong for MiniP; frr_bgp for BGP
    * [Testing Services](panther/plugins/services/testers/__init__.py) — Ivy formal verification, custom testers

**Plugin System Features:**
- **Automatic Discovery**: Decorator-based registration with metadata validation
- **Dependency Management**: Semantic versioning and automatic dependency resolution
- **Version Configurations**: Protocol version-specific configurations (rfc9000, draft29, etc.)
- **Event Integration**: Built-in event emission and coordination across plugin lifecycle
- **Configuration Schema**: Validation with Pydantic models, with auto-fixing capabilities

### Developer Guide

13. [Contributing](CONTRIBUTING.md)
14. [Plugin Development Guide](panther/plugins/__init__.py) — module docstring covers all plugin types

### Project Information

15. [Changelog](CHANGELOG.md)
16. [License](LICENSE.md)
17. [Code Reference (online)](https://elniak.github.io/PANTHER/panther/panther/)


## Documentation

For detailed information on using PANTHER, see the:

* [elniak.github.io/PANTHER](https://elniak.github.io/PANTHER)

## Contributing

Contributions are welcome! To get started:

* Fork the repository.
* Create a new branch for your feature or bug fix.
* Submit a pull request to the branch `production` with a clear description of your changes.

For the project structure and the rules for documentation, see the [Contribution Guide](CONTRIBUTING.md).

## Contact

For support or inquiries, please contact:

* ElNiak
* Open an issue on the GitHub repository.

---

## :book: References

For further reading and context on the topics and methodologies used in this tool, refer to the following articles:

* Crochet, C., Aoga, J., & Legay, A. (2024). Formally Discovering and Reproducing Network Protocols Vulnerabilities (NordSec24).

```bibtex
@techreport{crochet2024formally,
  title={Formally Discovering and Reproducing Network Protocols Vulnerabilities},
  author={Crochet, Christophe and Aoga, John and Legay, Axel},
  year={2024},
  url={https://dial.uclouvain.be/pr/boreal/object/boreal:292503}
}
```

* Rousseaux, T., Crochet, C., Aoga, J., Legay, A. (2024). Network Simulator-Centric Compositional Testing. In: Castiglioni, V., Francalanza, A. (eds) Formal Techniques for Distributed Objects, Components, and Systems. FORTE 2024. Lecture Notes in Computer Science, vol 14678. Springer, Cham. <https://doi.org/10.1007/978-3-031-62645-6_10>

```bibtex
@inproceedings{rousseaux2024network,
  title={Network Simulator-Centric Compositional Testing},
  author={Rousseaux, Tom and Crochet, Christophe and Aoga, John and Legay, Axel},
  booktitle={International Conference on Formal Techniques for Distributed Objects, Components, and Systems},
  pages={177--196},
  year={2024},
  organization={Springer},
  doi={https://doi.org/10.1007/978-3-031-62645-6_10}
}
```

* Crochet, C., Rousseaux, T., Piraux, M., Sambon, J.-F., & Legay, A. (2021). Verifying quic implementations using ivy. In *Proceedings of the 2021 Workshop on Evolution, Performance and Interoperability of QUIC*. [DOI](https://doi.org/10.1145/3488660.3493803)

```bibtex
@inproceedings{crochet2021verifying,
  title={Verifying QUIC implementations using Ivy},
  author={Crochet, Christophe and Rousseaux, Tom and Piraux, Maxime and Sambon, Jean-Fran{\c{c}}ois and Legay, Axel},
  booktitle={Proceedings of the 2021 Workshop on Evolution, Performance and Interoperability of QUIC},
  pages={35--41},
  year={2021},
  url={https://dl.acm.org/doi/abs/10.1145/3488660.3493803}
}
```

* Crochet, C., & Sambon, J.-F. (2021). Towards verification of QUIC and its extensions. (Master's thesis, UCL - Ecole polytechnique de Louvain). Available at [UCLouvain](http://hdl.handle.net/2078.1/thesis:30559). Keywords: QUIC, Formal Verification, RFC, IETF, Specification, Ivy, Network.

```bibtex
@article{crochettowards,
  title={Towards verification of QUIC and its extensions},
  author={Crochet, Christophe and Sambon, Jean-Fran{\c{c}}ois},
  year={2021},
  url={https://dial.uclouvain.be/downloader/downloader.php?pid=thesis%3A30559&datastream=PDF_01&cover=cover-mem}
}
```

For other useful resources, see the following:

* McMillan, K. L., & Padon, O. (2018). Deductive Verification in Decidable Fragments with Ivy. In A. Podelski (Ed.), *Static Analysis - 25th International Symposium, SAS 2018, Freiburg, Germany, August 29-31, 2018, Proceedings* (pp. 43–55). Springer. [DOI](https://doi.org/10.1007/978-3-319-99725-4_4) - PDF

* Taube, M., Losa, G., McMillan, K. L., Padon, O., Sagiv, M., Shoham, S., Wilcox, J. R., & Woos, D. (2018). Modularity for decidability of deductive verification with applications to distributed systems. In *Proceedings of the 39th ACM SIGPLAN Conference on Programming Language Design and Implementation, PLDI 2018, Philadelphia, PA, USA, June 18-22, 2018* (pp. 662–677). ACM. [DOI](https://doi.org/10.1145/3192366.3192414)

* Padon, O., Hoenicke, J., McMillan, K. L., Podelski, A., Sagiv, M., & Shoham, S. (2018). Temporal Prophecy for Proving Temporal Properties of Infinite-State Systems. In *2018 Formal Methods in Computer Aided Design, FMCAD 2018, Austin, TX, USA, October 30 - November 2, 2018* (pp. 1–11). IEEE. [DOI](https://doi.org/10.23919/FMCAD.2018.8603008) - PDF

* Padon, O., McMillan, K. L., Panda, A., Sagiv, M., & Shoham, S. (2016). Ivy: safety verification by interactive generalization. In *Proceedings of the 37th ACM SIGPLAN Conference on Programming Language Design and Implementation, PLDI 2016, Santa Barbara, CA, USA, June 13-17, 2016* (pp. 614–630). ACM. [DOI](https://doi.org/10.1145/2908080.2908118)

* McMillan, K. L. (2016). Modular specification and verification of a cache-coherent interface. In *2016 Formal Methods in Computer-Aided Design, FMCAD 2016, Mountain View, CA, USA, October 3-6, 2016* (pp. 109–116). [DOI](https://doi.org/10.1109/FMCAD.2016.7886668)

* McMillan, K. L., & Zuck, L. D. (2019). Formal specification and testing of QUIC. In *Proceedings of ACM Special Interest Group on Data Communication (SIGCOMM’19)*. ACM. Note: to appear. PDF

* [Ivy Documentation](https://microsoft.github.io/ivy/)

* [Ivy GitHub Repository](https://github.com/microsoft/ivy)

<picture>
  <source
    media="(prefers-color-scheme: dark)"
    srcset="
      https://api.star-history.com/svg?repos=ElNiak/PANTHER&type=Date&theme=dark
    "
  />
  <source
    media="(prefers-color-scheme: light)"
    srcset="
      https://api.star-history.com/svg?repos=ElNiak/PANTHER&type=Date
    "
  />
  <img
    alt="Star History Chart"
    src="https://api.star-history.com/svg?repos=ElNiak/PANTHER&type=Date"
  />
</picture>

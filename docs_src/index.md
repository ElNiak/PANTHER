---
hide:
  - navigation
  - toc
---

<div class="hero" markdown>

# PANTHER

**Protocol Analysis and Testing Harness for Extensible Research**

PANTHER is a modular framework for testing network protocol implementations
under realistic conditions. Define experiments in YAML, run them in isolated
Docker environments, and get structured results with formal verification support.

</div>

<div class="grid cards" markdown>

-   :material-test-tube:{ .lg .middle } __Protocol Testing__

    ---

    Test QUIC and custom protocol implementations under failure, jitter, or adverse timing conditions.

    [:octicons-arrow-right-24: Tutorials](tutorials/first_experiment.md)

-   :material-check-decagram:{ .lg .middle } __Formal Verification__

    ---

    Run Ivy-based conformance checks in deterministic network simulation with Shadow.

    [:octicons-arrow-right-24: The Ivy tester](panther/plugins/services/testers/panther_ivy/README.md)

-   :material-puzzle:{ .lg .middle } __Plugin System__

    ---

    Extend PANTHER with new protocols, services, profilers, or network backends with minimal boilerplate.

    [:octicons-arrow-right-24: Write a plugin](tutorials/writing_a_plugin.md)

-   :material-docker:{ .lg .middle } __Docker Environments__

    ---

    Every experiment runs in an isolated container environment defined by a single YAML file.

    [:octicons-arrow-right-24: Run an experiment](how-to/run_experiment.md)

</div>

## Quick Start

The example configurations and the sources of the Ivy tester's image are in the repository, not in the installed
package, so clone it and install from it in editable mode. The run needs Docker, whose first build of the images takes
about 10 minutes:

```bash
git clone --recurse-submodules https://github.com/ElNiak/PANTHER.git
cd PANTHER
python -m venv .venv && source .venv/bin/activate
pip install -e .
panther run --config experiment-config/protocols/quic/quic_demo_quickstart.yaml --test "QUIC Connection (PicoQUIC)"
```

The [Quick Start](QUICK_START.md) explains this experiment and what to expect: without a tester, a test ends as failed
also when the connection worked. The [Installation Guide](INSTALL.md) has the requirements and the other ways to install.

## Documentation Structure

<div class="grid cards" markdown>

-   :material-school:{ .lg .middle } __Tutorials__

    ---

    Step-by-step guides to get started with PANTHER.

    [:octicons-arrow-right-24: Start learning](QUICK_START.md)

-   :material-directions:{ .lg .middle } __How-To Guides__

    ---

    Practical recipes for common tasks.

    [:octicons-arrow-right-24: Find a guide](how-to/run_experiment.md)

-   :material-lightbulb:{ .lg .middle } __Explanation__

    ---

    Understand PANTHER's architecture and design decisions.

    [:octicons-arrow-right-24: Read more](workflow.md)

-   :material-book-open-variant:{ .lg .middle } __Reference__

    ---

    API docs, CLI reference, and configuration schema.

    [:octicons-arrow-right-24: Browse reference](reference/cli.md)

</div>

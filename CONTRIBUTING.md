# Contributing

> [!NOTE]
> "Quick Navigation"
> - [Project Structure](#open_file_folder-project-structure)
> - [Documentation Guidelines](#contributing-to-panther-documentation)
> - [Admonitions Guide](#admonitions-usage-guide)
> - [Review Process](#documentation-review-process)

## :open_file_folder: Project Structure

The PANTHER project is organized into the following key directories:

```text
experiment-config/      # Experiments configurations files
tests/                  # Test suite
outputs/                # Experiment results and logs
panther/
├── cli/                 # Command-line interface
├── config/              # Configuration models, loading and validation
├── core/                # Core experiment logic
├── plugins/             # Plugin implementations for protocols, environments, etc.
├──── services/          # Protocol implementations
├────── iut/             # Protocol-specific implementations
├────────── quic/        # QUIC protocol implementations
├──────────── picoquic/  # Picoquic implementation
├──────────── ...
├────────── minip/       # MiniP protocol implementations
├────────── ...
├────── testers/         # Testers for protocol implementations
├────────── panther_ivy/ # Ivy tester implementation
├──── environments/      # Environment configurations
├────── network_environment/    # Network environment configurations
├────────── docker_compose/     # Docker Compose configurations
├────────── shadow_ns/          # Shadow NS configurations
├────────── localhost_single_container/     # Localhost single container configurations
├────── execution_environment/  # Execution environment configurations
├────────── strace/             # Strace configurations
├────────── gperf_heap/         # Gperf Heap profiling configurations
├────────── gperf_cpu/          # Gperf CPU profiling configurations
├──── protocols/         # Protocol definitions
└── __main__.py          # Entry point of `python -m panther`
```

---

## Contributing to PANTHER Documentation

This guide provides standards and procedures for contributing to PANTHER documentation.

## Documentation Principles

1. **Accuracy**: All documentation must reflect the current codebase.
2. **Verifiability**: Technical statements should include source references.
3. **Structure**: Follow the established hierarchical organization.
4. **Conciseness**: Top-level documents should be ≤ 300 lines.
5. **Clarity**: Write in clear, accessible language.

## Documentation Structure

PANTHER's documentation is organized into several categories:

1. **Core Documentation**: Main project documents like README.md, CONTRIBUTING.md, and workflow.md
2. **Code-as-Docs**: Package documentation lives in `__init__.py` module docstrings, rendered by mkdocstrings/Griffe
3. **API Documentation**: Generated from Python docstrings
4. **User Guides**: Tutorials and how-to guides in `docs_src/`
5. **Development Guides**: Technical information for contributors

All documentation should follow the established hierarchy and use relative links to reference other documents.

## Adding New Documentation

### For New Plugins

> [!WARNING]
> "Plugin Development Requirements"
> Before creating a new plugin, ensure you understand the plugin architecture by reading the [Plugin System docs](panther/plugins/__init__.py) and the relevant type-specific `__init__.py` files. All plugins must implement the required interfaces and follow naming conventions.

1. Add documentation as a module docstring in your plugin's `__init__.py` (see [Plugin System docs](panther/plugins/__init__.py) for examples).
2. Leave the MkDocs nav as it is: the documentation build generates the code reference and the plugin inventory from the code.
3. Ensure all examples are tested and functional.

### For Existing Components

1. Include source references for all technical statements.
2. Keep overview files concise, linking to detailed documentation.

## Source Verification

Include source references for technical statements using HTML comments:

```markdown
PANTHER supports plugin-based architecture.
<!-- src: /panther/plugins/plugin_interface.py -->
```

For statements that need verification, mark them clearly:

```markdown
// Use this format only during documentation development, not in final docs
The system can handle multiple concurrent test runs.
<!-- Note: This needs verification once benchmarks are complete -->
```

## Documentation CI Pipeline

On a pull request to `production`, the documentation workflow (`.github/workflows/pr-generate-docs.yaml`):

1. Builds the documentation with `panther docs build`
2. Builds the site again with `mkdocs build --strict`, which fails on any warning

It does not check source references or statements marked for verification: a reviewer does.

## Documentation Tools and Workflow

PANTHER provides documentation generation tools in `panther/tools/docs_gen/`:

1. **Plugin Inventory** - `panther/tools/docs_gen/generate_plugin_inventory.py`: Writes the plugin inventory from the plugin registry
2. **Docstring Coverage** - `panther/tools/docs_gen/check_docstring_coverage.py`: Checks that the packages' `__init__.py` files have a module docstring

## Writing Style

General formatting guidelines:

1. Use active voice and present tense
2. Specify language for all code blocks
3. Use second person for instructions
4. Include tables for parameter documentation
5. Use admonitions for important information

## Admonitions Usage Guide

PANTHER documentation uses call-out blocks to highlight important information: GitHub callouts in the Markdown files outside `docs_src/`, which the documentation build turns into Material for MkDocs admonitions, and MkDocs admonitions (`!!! note`) in `docs_src/`. Use admonitions strategically to improve readability and user experience.

### Admonition Types Reference

The admonition types of MkDocs (a GitHub callout is one of `NOTE`, `TIP`, `IMPORTANT`, `WARNING` and `CAUTION`):

| Type | Purpose | Use Cases |
|------|---------|-----------|
| `info` | General information | System requirements, platform notes |
| `tip` | Helpful suggestions | Best practices, recommended approaches |
| `note` | Additional details | Clarifications, alternative methods |
| `warning` | Important cautions | Prerequisites, potential issues |
| `danger` | Critical alerts | Failures, security issues, data loss |
| `example` | Demonstrations | Code samples, configurations |

### Best Practices

> [!TIP]
> "Strategic Placement Guidelines"
> - **Maximum one admonition per screenful** to avoid visual clutter
> - Place admonitions **before** the content they relate to
> - Use **specific, descriptive titles** rather than generic ones
> - Keep admonition content **concise and focused**

### Basic Syntax

```markdown
> [!NOTE]
> "Descriptive Title"
> Content goes here, each line after a `>`.
>
> Can include multiple paragraphs and code blocks.
```

### Examples

**System Requirements:**

```markdown
> [!NOTE]
> "System Requirements"
> **Target platform:** Linux (x86-64) with Docker >= 27
```

**Best Practices:**

```markdown
> [!TIP]
> "Recommended Setup"
> Using a virtual environment is highly recommended.
```

**Critical Warnings:**

```markdown
> [!CAUTION]
> "Common Failure Points"
> Most issues occur during plugin loading or container builds.
```

## Documentation Review Process

1. **Self-review**: Ensure your documentation follows all guidelines.
2. **Peer review**: Have another contributor review your documentation.
3. **Verification**: Ensure all technical statements have source references.
4. **Integration**: Update any affected index files or links.

## Tools and Resources

- [MkDocs Material Theme Reference](https://squidfunk.github.io/mkdocs-material/reference/)
- [Markdown Lint Rules](https://github.com/DavidAnson/markdownlint/blob/main/doc/Rules.md)
- [Plugin Development Guide](panther/plugins/__init__.py) (module docstring); `panther create plugin` writes a new plugin's files

"""The pages that the documentation site had before its reorganisation.

``gen_redirects.py`` leads their addresses to the pages that took their place.
"""

_ENVIRONMENTS = "plugins/environments"
_EXECUTION = f"{_ENVIRONMENTS}/execution_environment"
_NETWORK = f"{_ENVIRONMENTS}/network_environment"
_PROTOCOLS = "plugins/protocols"
_IUT = "plugins/services/iut"

# Each page at the top of the previous site, with the package it was about
PACKAGE_OF_PAGE = {
    "cli_click": "cli",
    "client_server_protocols": f"{_PROTOCOLS}/client_server",
    "config": "config",
    "config_core": "config/core",
    "config_core_components": "config/core/components",
    "config_core_mixins": "config/core/mixins",
    "core": "core",
    "core_command_processor": "core/command_processor",
    "core_events": "core/events",
    "core_metrics": "core/metrics",
    "core_observer": "core/observer",
    "core_utils": "core/utils",
    "environment_plugins": _ENVIRONMENTS,
    "execution_environment": _EXECUTION,
    "iut_development": _IUT,
    "iut_http": _IUT,
    "iut_minip": f"{_IUT}/minip",
    "iut_minip_ping_pong": f"{_IUT}/minip/ping_pong",
    "iut_plugins": _IUT,
    "iut_quic_overview": f"{_IUT}/quic",
    "network_environment": _NETWORK,
    "panther_overview": "",
    "peer_to_peer_protocols": f"{_PROTOCOLS}/peer_to_peer",
    "plugin_development": "plugins",
    "plugin_development_environment": _ENVIRONMENTS,
    "plugin_development_execution": _EXECUTION,
    "plugin_development_network": _NETWORK,
    "plugin_services_base": "plugins/services/base",
    "plugins_overview": "plugins",
    "protocol_bittorrent": f"{_PROTOCOLS}/peer_to_peer",
    "protocol_development": _PROTOCOLS,
    "protocol_http": f"{_PROTOCOLS}/client_server",
    "protocol_minip": f"{_PROTOCOLS}/client_server/minip",
    "protocol_plugins": _PROTOCOLS,
    "protocol_quic": f"{_PROTOCOLS}/client_server/quic",
    "service_development": "plugins/services",
    "service_plugins": "plugins/services",
    "testers_development": "plugins/services/testers",
    "testing_services": "plugins/services/testers",
    "tools_docs_gen": "tools/docs_gen",
    "webapp": "webapp",
    **{
        f"execution_{name}": f"{_EXECUTION}/{name}"
        for name in (
            "gperf_cpu",
            "gperf_heap",
            "helgrind",
            "iterations",
            "memcheck",
            "strace",
        )
    },
    **{
        f"network_{name}": f"{_NETWORK}/{name}"
        for name in ("docker_compose", "localhost_single_container", "shadow_ns")
    },
    **{
        f"iut_quic_{name}": f"{_IUT}/quic/{name}"
        for name in (
            "aioquic",
            "lsquic",
            "mvfst",
            "picoquic",
            "picoquic_shadow",
            "quant",
            "quic_go",
            "quiche",
            "quinn",
        )
    },
}

# The other pages that a package had at its place below panther/. None of them
# has a page of its own today; the page of the package is the nearest.
PAGES_BELOW_PACKAGE = {
    "": ("SUMMARY",),
    "builder_metrics": ("metrics",),
    "config": ("DEVELOPER_GUIDE", "api_reference"),
    "core": ("api_reference", "tutorial/quickstart"),
    "core/command_processor": (
        "ADVANCED_PATTERNS",
        "DEVELOPER_GUIDE",
        "DOCUMENTATION_METRICS",
        "PERFORMANCE_GUIDE",
        "api_reference",
        "tutorial/quickstart",
    ),
    "core/events": (
        "DEVELOPER_GUIDE",
        "DOCUMENTATION_CHECKLIST",
        "api_reference",
        "tutorial/quickstart",
    ),
    "core/observer": (
        "DEVELOPER_GUIDE",
        "DOCUMENTATION_CHECKLIST",
        "api_reference",
        "tutorial/quickstart",
    ),
    "core/utils": (
        "CONTRIBUTING",
        "DEVELOPER_GUIDE",
        "FINAL_DOCUMENTATION_SUMMARY",
        "api_reference",
        "documentation_checklist",
        "examples/basic_setup",
        "migration_guide",
        "performance_analysis",
        "tutorial/quickstart",
    ),
    "plugins": ("PLUGIN_README_TEMPLATE", "plugin_template"),
    _ENVIRONMENTS: ("development",),
    _EXECUTION: ("development",),
    _NETWORK: ("TODO", "development"),
    _PROTOCOLS: ("DEVELOPER_GUIDE", "api_reference"),
    _IUT: ("development",),
    "plugins/services/testers": ("development",),
    "tools/docs_gen": ("INTEGRATION_INSTRUCTIONS",),
}

_IVY_TESTER = "panther/plugins/services/testers/panther_ivy"
_IVY_TESTS = f"{_IVY_TESTER}/protocol-testing"
_WRITING_A_PLUGIN = "tutorials/writing_a_plugin.md"

# Each old page whose text has a better place today than a package's page, with
# the source path of that place
NEW_PAGE_OF_PAGE = {
    "tests": "contributing.md",
    "panther/tutorial/quickstart": "QUICK_START.md",
    "panther/cli_click/index": "reference/cli.md",
    "panther/config/tutorial/quickstart": "how-to/configuration.md",
    "panther/core/DEVELOPER_GUIDE": "workflow.md",
    "panther/plugins/development": _WRITING_A_PLUGIN,
    "panther/plugins/services/development": _WRITING_A_PLUGIN,
    "panther/plugins/protocols/development": "how-to/add_protocol.md",
    # It had a second page beside the file that the build writes
    "panther/plugins/plugins_inventory": "plugins_inventory.md",
    "tester_panther_ivy": f"{_IVY_TESTER}/README.md",
    # Tests whose models are gone
    **{
        f"{_IVY_TESTS}/{test}": "reference/ivy_models.md"
        for test in (
            "apt/apt_protocols/quic/quic_tests/client_tests/ping_client_test",
            "apt/apt_protocols/quic/quic_tests/server_tests/ping_server_test",
            "apt/apt_tests/mim_tests/mim_test_template",
            "quic/quic_tests/client_tests/ping_client_test",
            "quic/quic_tests/server_tests/ping_server_test",
            "quic/quic_tests/server_tests/quic_server_test_attacker_reflection",
            "quic/quic_tests/server_tests/multiple_client/"
            "quic_server_test_retry_reuse_key",
        )
    },
}

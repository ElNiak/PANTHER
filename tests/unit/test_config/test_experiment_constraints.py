"""Tests for experiment config constraints."""

import pytest
from pydantic import ValidationError

from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.components.validators import validate_config_dict
from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.config.core.models.experiment import StepsConfig, TestConfig


class TestExperimentConstraints:
    def test_wait_too_high(self):
        with pytest.raises(Exception):
            StepsConfig(wait=100000)

    def test_iterations_too_high(self):
        with pytest.raises(Exception):
            TestConfig(
                name="test",
                network_environment={"type": "docker_compose"},
                services={
                    "s": {
                        "implementation": {"name": "test", "type": "iut"},
                        "protocol": {"name": "quic", "role": "server"},
                    }
                },
                iterations=1001,
            )

    def test_name_empty(self):
        with pytest.raises(Exception):
            TestConfig(
                name="",
                network_environment={"type": "docker_compose"},
                services={
                    "s": {
                        "implementation": {"name": "test", "type": "iut"},
                        "protocol": {"name": "quic", "role": "server"},
                    }
                },
            )

    def test_timeout_too_high(self):
        with pytest.raises(Exception):
            TestConfig(
                name="test",
                network_environment={"type": "docker_compose"},
                services={
                    "s": {
                        "implementation": {"name": "test", "type": "iut"},
                        "protocol": {"name": "quic", "role": "server"},
                    }
                },
                timeout=100000,
            )


def _test_with_execution_environments(entries):
    return {
        "name": "test",
        "network_environment": {"type": "docker_compose"},
        "execution_environment": entries,
        "services": {
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
            },
            "tester": {
                "implementation": {"name": "panther_ivy", "type": "TESTERS"},
                "protocol": {"name": "quic", "role": "client", "target": "server"},
            },
        },
    }


def _test_with_execution_environment(services_list):
    return _test_with_execution_environments(
        [{"type": "gdb", "services": services_list}]
    )


class TestExecutionEnvironmentServices:
    @pytest.mark.parametrize("env_type", ["gdb", "strace", "iterations"])
    def test_loading_refuses_an_empty_services_list(self, env_type):
        data = _test_with_execution_environments([{"type": env_type, "services": []}])

        with pytest.raises(ValidationError) as raised:
            ExperimentBuilder().build({"tests": [data]})

        assert (
            "An empty services list wraps no service; leave services out for the "
            "default, or name the services to wrap"
        ) in str(raised.value)

    def test_a_services_list_naming_the_tests_services_is_kept(self):
        test = TestConfig(**_test_with_execution_environment(["tester", "server"]))

        assert "services" in ExecutionEnvironmentConfig.model_fields
        assert test.execution_environment[0].services == ["tester", "server"]

    def test_without_a_services_list_the_entry_holds_none(self):
        test = TestConfig(**_test_with_execution_environment(None))

        assert "services" in ExecutionEnvironmentConfig.model_fields
        assert test.execution_environment[0].services is None

    def test_a_services_list_naming_an_unknown_service_is_refused(self):
        with pytest.raises(ValidationError) as raised:
            TestConfig(**_test_with_execution_environment(["server", "client"]))

        assert (
            "Execution environment 'gdb' lists unknown service 'client' in its "
            "services; the test's services are server, tester"
        ) in str(raised.value)

    def test_loading_refuses_a_services_list_naming_an_unknown_service(self):
        with pytest.raises(ValueError, match="unknown service 'client'"):
            ExperimentBuilder().build(
                {"tests": [_test_with_execution_environment(["client"])]}
            )

    def test_a_refused_assignment_of_services_leaves_the_old_services(self):
        test = TestConfig(**_test_with_execution_environment(["tester"]))
        server = test.services["server"]

        with pytest.raises(ValidationError, match="unknown service 'tester'"):
            test.services = {"server": server}

        assert list(test.services) == ["server", "tester"]

    def test_a_refused_assignment_of_execution_environments_leaves_the_old_ones(
        self,
    ):
        test = TestConfig(**_test_with_execution_environment(["tester"]))

        with pytest.raises(ValidationError, match="unknown service 'client'"):
            test.execution_environment = [{"type": "gdb", "services": ["client"]}]

        assert [entry.services for entry in test.execution_environment] == [["tester"]]

    def test_an_unrelated_assignment_after_a_nested_change_is_applied(self):
        test = TestConfig(**_test_with_execution_environment(["tester"]))
        test.execution_environment[0].services = ["client"]

        test.timeout = 10

        assert test.timeout == 10
        assert test.execution_environment[0].services == ["client"]
        with pytest.raises(ValidationError, match="unknown service 'client'"):
            TestConfig(**test.model_dump())


def _refusal_of_the_builder(data):
    with pytest.raises(ValueError) as raised:
        ExperimentBuilder().build({"tests": [data]})
    return str(raised.value)


class TestRepeatedExecutionEnvironmentTypes:
    def test_loading_refuses_two_entries_of_one_type(self):
        # A run would give the second gdb the first one's list, so the server
        # would run once while the tester loops.
        message = _refusal_of_the_builder(
            _test_with_execution_environments(
                [
                    {"type": "gdb", "services": ["server"]},
                    {"type": "iterations", "iterations": 3},
                    {"type": "gdb", "services": ["server", "tester"]},
                ]
            )
        )

        assert (
            "Test 'test' lists a type more than once in its "
            "execution_environment: 'gdb' at positions 1 and 3 (counting enabled "
            "entries only). A run gives every entry of a type the first one's "
            "settings: keep one enabled entry of each type"
        ) in message

    def test_the_repeated_type_is_refused_before_the_iterations_order(self):
        message = _refusal_of_the_builder(
            _test_with_execution_environments(
                [
                    {"type": "gdb", "services": ["server"]},
                    {"type": "iterations", "iterations": 3},
                    {"type": "gdb", "services": ["server"]},
                ]
            )
        )

        assert "'gdb' at positions 1 and 3" in message
        # Its hint would send the user to edit the second gdb entry.
        assert "listed after 'iterations'" not in message

    def test_one_refusal_names_every_repeated_type_and_all_its_positions(self):
        types = ("strace", "gdb", "strace", "memcheck", "gdb", "strace")

        message = _refusal_of_the_builder(
            _test_with_execution_environments([{"type": name} for name in types])
        )

        assert (
            "'strace' at positions 1, 3 and 6; 'gdb' at positions 2 and 5 (counting"
        ) in message
        assert "memcheck' at" not in message

    def test_the_builder_and_validate_config_dict_name_the_same_positions(self):
        # The builder drops the disabled entries before the test is built;
        # validate_config_dict, which the webapp's editor uses, keeps them.
        data = _test_with_execution_environments(
            [
                {"type": "strace", "enabled": False},
                {"type": "gdb"},
                {"type": "strace"},
                {"type": "gdb"},
            ]
        )

        result = validate_config_dict({"tests": [data]})

        positions = "execution_environment: 'gdb' at positions 1 and 3 (counting"
        assert [error.message for error in result.errors if positions in error.message]
        assert positions in _refusal_of_the_builder(data)

    def test_a_test_without_a_name_is_told_of_both_faults(self):
        data = _test_with_execution_environments([{"type": "gdb"}, {"type": "gdb"}])
        del data["name"]

        with pytest.raises(ValidationError) as raised:
            TestConfig(**data)

        assert "\nname\n  Field required" in str(raised.value)
        assert "Test '?' lists a type more than once" in str(raised.value)

    def test_an_assignment_repeating_a_type_is_refused_and_not_applied(self):
        test = TestConfig(**_test_with_execution_environments([{"type": "gdb"}]))

        with pytest.raises(ValidationError, match="'strace' at positions 1 and 2"):
            test.execution_environment = [{"type": "strace"}, {"type": "strace"}]

        assert [entry.type for entry in test.execution_environment] == ["gdb"]

    # The two tests below are controls against an over-broad check: they also
    # pass with the repeated-type check removed.

    def test_a_disabled_entry_beside_an_enabled_one_of_its_type_loads(self):
        """Control: passes without the repeated-type check."""
        data = _test_with_execution_environments(
            [{"type": "gdb", "enabled": False}, {"type": "gdb"}]
        )

        assert not [
            error.message
            for error in validate_config_dict({"tests": [data]}).errors
            if "execution_environment" in f"{error.field} {error.message}"
        ]
        [test] = ExperimentBuilder().build({"tests": [data]}).tests
        assert [entry.type for entry in test.execution_environment] == ["gdb"]

    def test_two_disabled_entries_of_one_type_are_kept_by_a_direct_build(self):
        """Control: passes without the repeated-type check."""
        test = TestConfig(
            **_test_with_execution_environments(
                [{"type": "gdb", "enabled": False}, {"type": "gdb", "enabled": False}]
            )
        )

        assert [entry.enabled for entry in test.execution_environment] == [False, False]


ITERATIONS_THEN_STRACE_REFUSAL = (
    "Execution environment 'strace' is listed after 'iterations' and does not "
    "wrap tester, which 'iterations' wraps: an environment listed after "
    "'iterations' must wrap every service 'iterations' wraps. List "
    "'iterations' last, or give 'strace' a services list naming server, tester"
)


class TestExecutionEnvironmentsAfterIterations:
    def test_an_iut_only_environment_after_iterations_is_refused(self):
        with pytest.raises(ValidationError) as raised:
            TestConfig(
                **_test_with_execution_environments(
                    [{"type": "iterations", "iterations": 3}, {"type": "strace"}]
                )
            )

        assert ITERATIONS_THEN_STRACE_REFUSAL in str(raised.value)

    def test_loading_refuses_an_iut_only_environment_after_iterations(self):
        with pytest.raises(ValueError) as raised:
            ExperimentBuilder().build(
                {
                    "tests": [
                        _test_with_execution_environments(
                            [
                                {"type": "iterations", "iterations": 3},
                                {"type": "strace"},
                            ]
                        )
                    ]
                }
            )

        assert ITERATIONS_THEN_STRACE_REFUSAL in str(raised.value)

    def test_validate_config_dict_refuses_an_iut_only_environment_after_iterations(
        self,
    ):
        # The webapp's YAML editor validates through validate_config_dict, whose
        # ExperimentConfig(**data) check refuses this order before any build.
        result = validate_config_dict(
            {
                "tests": [
                    _test_with_execution_environments(
                        [{"type": "iterations", "iterations": 3}, {"type": "strace"}]
                    )
                ]
            }
        )

        assert any(
            "listed after 'iterations'" in error.message for error in result.errors
        )

    def test_assigning_services_with_one_the_later_entry_leaves_out_is_refused(
        self,
    ):
        test = TestConfig(
            **_test_with_execution_environments(
                [
                    {"type": "iterations", "iterations": 3},
                    {"type": "strace", "services": ["server", "tester"]},
                ]
            )
        )
        services = dict(test.services)
        services["server2"] = services["server"]

        with pytest.raises(ValidationError, match="does not wrap server2"):
            test.services = services

        assert list(test.services) == ["server", "tester"]

    def test_a_services_list_naming_too_few_services_after_iterations_is_refused(
        self,
    ):
        with pytest.raises(ValidationError, match="does not wrap server"):
            TestConfig(
                **_test_with_execution_environments(
                    [
                        {"type": "iterations", "iterations": 3},
                        {"type": "gdb", "services": ["tester"]},
                    ]
                )
            )

    def test_a_later_iterations_is_told_to_name_the_services_as_written(self):
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": 3},
                # Disabled, so its type is not repeated: a test built
                # directly keeps the entry and checks its order.
                {
                    "type": "iterations",
                    "iterations": 3,
                    "services": ["Server"],
                    "enabled": False,
                },
            ]
        )
        data["services"] = {
            "Server": data["services"]["server"],
            "Tester": {
                **data["services"]["tester"],
                "protocol": {"name": "quic", "role": "client", "target": "Server"},
            },
        }

        with pytest.raises(ValidationError) as raised:
            TestConfig(**data)

        # Listing it last would not help: it is iterations itself.
        message = str(raised.value)
        assert "List 'iterations' last" not in message
        assert (
            "wraps. Give 'iterations' a services list naming Server, Tester" in message
        )

    def test_an_assignment_putting_iterations_first_is_refused_and_not_applied(
        self,
    ):
        test = TestConfig(
            **_test_with_execution_environments(
                [{"type": "strace"}, {"type": "iterations", "iterations": 3}]
            )
        )

        with pytest.raises(ValidationError, match="listed after 'iterations'"):
            test.execution_environment = [
                {"type": "iterations", "iterations": 3},
                {"type": "strace"},
            ]

        assert [entry.type for entry in test.execution_environment] == [
            "strace",
            "iterations",
        ]

    @pytest.mark.parametrize(
        "iterations_entry",
        [{"type": "iterations", "iterations": 1}, {"type": "iterations"}],
        ids=["count-1", "no-count"],
    )
    def test_an_iterations_that_runs_once_constrains_nothing(self, iterations_entry):
        # It writes no wrapper, so nothing keeps looping.
        data = _test_with_execution_environments(
            [iterations_entry, {"type": "strace", "services": ["tester"]}]
        )

        [test] = ExperimentBuilder().build({"tests": [data]}).tests

        assert [entry.type for entry in test.execution_environment] == [
            "iterations",
            "strace",
        ]

    @pytest.mark.parametrize("count", ["3", None], ids=["str", "none"])
    def test_an_iterations_count_that_is_not_an_int_is_still_checked(self, count):
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": count},
                {"type": "strace", "services": ["tester"]},
            ]
        )

        with pytest.raises(ValidationError, match="listed after 'iterations'"):
            TestConfig(**data)

    def test_a_test_with_no_iut_is_not_checked(self):
        # strace wraps nothing and the tester loops as under iterations alone.
        data = _test_with_execution_environments(
            [{"type": "iterations", "iterations": 3}, {"type": "strace"}]
        )
        del data["services"]["server"]
        data["services"]["tester"]["protocol"] = {"name": "quic", "role": "server"}

        test = TestConfig(**data)

        assert list(test.services) == ["tester"]

    @pytest.mark.parametrize(
        "env_type, flag",
        [
            ("gdb", "debug_compatible"),
            ("gperf_cpu", "gperf_compatible"),
            ("gperf_heap", "gperf_compatible"),
        ],
        ids=["gdb", "gperf_cpu", "gperf_heap"],
    )
    def test_a_later_environment_whose_flag_turns_off_a_looped_service_is_refused(
        self, env_type, flag
    ):
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": 3},
                {"type": env_type, "services": ["server", "tester"]},
            ]
        )
        data["services"]["server"]["implementation"][flag] = False

        with pytest.raises(ValidationError) as raised:
            TestConfig(**data)

        assert (
            f"Execution environment '{env_type}' is listed after 'iterations' and "
            f"does not wrap server (server: its implementation sets {flag} to "
            "false), which 'iterations' wraps: an environment listed after "
            "'iterations' must wrap every service 'iterations' wraps. List "
            f"'iterations' last, or set {flag} to true for server"
        ) in str(raised.value)
        # The list already names the server: the flag alone is the fix.
        assert "a services list naming" not in str(raised.value)

    def test_the_message_names_both_fixes_when_a_flag_and_the_default_leave_out(
        self,
    ):
        # Without a list gdb selects the IUT only, and the IUT turns gdb off.
        data = _test_with_execution_environments(
            [{"type": "iterations", "iterations": 3}, {"type": "gdb"}]
        )
        data["services"]["server"]["implementation"]["debug_compatible"] = False

        with pytest.raises(ValidationError) as raised:
            TestConfig(**data)

        assert (
            "does not wrap server, tester (server: its implementation sets "
            "debug_compatible to false)"
        ) in str(raised.value)
        assert (
            "List 'iterations' last, or set debug_compatible to true for server "
            "and give 'gdb' a services list naming server, tester"
        ) in str(raised.value)

    @pytest.mark.parametrize(
        "services_list, turned_off",
        [(["tester"], "server"), (None, "tester")],
        ids=["list-names-the-tester-only", "no-list-and-the-tester-turns-gdb-off"],
    )
    def test_following_the_refusals_fix_once_lets_the_test_load(
        self, services_list, turned_off
    ):
        # The flag is not all that leaves the service out: the services list,
        # or without one the IUT-only default, leaves it out as well.
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": 3},
                {"type": "gdb", "services": services_list},
            ]
        )
        data["services"][turned_off]["implementation"]["debug_compatible"] = False

        with pytest.raises(ValidationError) as raised:
            TestConfig(**data)

        assert (
            "List 'iterations' last, or set debug_compatible to true for "
            f"{turned_off} and give 'gdb' a services list naming server, tester"
        ) in str(raised.value)
        data["services"][turned_off]["implementation"]["debug_compatible"] = True
        data["execution_environment"][1]["services"] = ["server", "tester"]

        [test] = ExperimentBuilder().build({"tests": [data]}).tests

        assert test.execution_environment[1].services == ["server", "tester"]

    def test_one_refusal_names_every_later_environment_and_all_their_fixes(self):
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": 3},
                {"type": "gdb", "services": ["tester"]},
                {"type": "strace"},
            ]
        )
        data["services"]["server"]["implementation"]["debug_compatible"] = False

        assert (
            "Execution environment 'gdb' is listed after 'iterations' and does not "
            "wrap server (server: its implementation sets debug_compatible to "
            "false), which 'iterations' wraps, and 'strace' is listed after "
            "'iterations' and does not wrap tester, which 'iterations' wraps: an "
            "environment listed after 'iterations' must wrap every service "
            "'iterations' wraps. List 'iterations' last, or set debug_compatible "
            "to true for server and give 'gdb' a services list naming server, "
            "tester and give 'strace' a services list naming server, tester"
        ) in _refusal_of_the_builder(data)

        # The named changes, made together once, are enough.
        data["services"]["server"]["implementation"]["debug_compatible"] = True
        for later in data["execution_environment"][1:]:
            later["services"] = ["server", "tester"]
        [test] = ExperimentBuilder().build({"tests": [data]}).tests
        assert [entry.type for entry in test.execution_environment] == [
            "iterations",
            "gdb",
            "strace",
        ]

    def test_an_entry_in_order_does_not_hide_one_after_it_that_is_not(self):
        message = _refusal_of_the_builder(
            _test_with_execution_environments(
                [
                    {"type": "iterations", "iterations": 3},
                    {"type": "gdb", "services": ["server", "tester"]},
                    {"type": "strace"},
                ]
            )
        )

        assert "'strace' is listed after 'iterations'" in message
        assert "'gdb' is listed after" not in message

    def test_a_flag_two_later_environments_read_is_named_once(self):
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": 3},
                {"type": "gperf_cpu", "services": ["server", "tester"]},
                {"type": "gperf_heap", "services": ["server", "tester"]},
            ]
        )
        data["services"]["server"]["implementation"]["gperf_compatible"] = False

        message = _refusal_of_the_builder(data)

        assert "'gperf_cpu' is listed after" in message
        assert "'gperf_heap' is listed after" in message
        # To the end of the message, which pydantic's own text follows.
        assert (
            "wraps. List 'iterations' last, or set gperf_compatible to true for "
            "server [type="
        ) in message

    def test_a_shared_flag_and_its_services_are_named_once_when_the_lists_differ(
        self,
    ):
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": 3},
                {"type": "gperf_cpu", "services": ["server"]},
                {"type": "gperf_heap", "services": ["tester"]},
            ]
        )
        for service in data["services"].values():
            service["implementation"]["gperf_compatible"] = False

        assert (
            "wraps. List 'iterations' last, or set gperf_compatible to true for "
            "server, tester and give 'gperf_cpu' a services list naming server, "
            "tester and give 'gperf_heap' a services list naming server, tester "
            "[type="
        ) in _refusal_of_the_builder(data)

    @pytest.mark.parametrize(
        "looped, selected",
        [("server", "tester"), ("tester", "server")],
        ids=["iterations-on-the-server", "iterations-on-the-tester"],
    )
    def test_the_list_to_give_keeps_the_services_the_later_environment_selects(
        self, looped, selected
    ):
        # A list naming only the looped service would stop gdb on the other.
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": 3, "services": [looped]},
                {"type": "gdb", "services": [selected]},
            ]
        )
        # Neither entry names this one, so the list does not either.
        data["services"]["bystander"] = {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "server"},
        }

        message = _refusal_of_the_builder(data)

        assert f"does not wrap {looped}, which 'iterations' wraps" in message
        # In the test's order, and to the end of the message.
        assert "give 'gdb' a services list naming server, tester [type=" in message

    def test_a_named_iterations_drops_the_reorder_hint_wherever_it_is_listed(self):
        with pytest.raises(ValidationError) as raised:
            TestConfig(
                **_test_with_execution_environments(
                    [
                        {"type": "iterations", "iterations": 3},
                        {
                            "type": "iterations",
                            "iterations": 3,
                            "services": ["server"],
                            "enabled": False,
                        },
                        {"type": "strace"},
                    ]
                )
            )

        message = str(raised.value)
        assert "List 'iterations' last" not in message
        assert (
            "wraps. Give 'iterations' a services list naming server, tester and "
            "give 'strace' a services list naming server, tester [type="
        ) in message

    def test_a_disabled_entry_of_the_same_type_does_not_repeat_the_list_to_give(
        self,
    ):
        with pytest.raises(ValidationError) as raised:
            TestConfig(
                **_test_with_execution_environments(
                    [
                        {"type": "iterations", "iterations": 3},
                        {"type": "gdb", "services": ["tester"], "enabled": False},
                        {"type": "strace"},
                        {"type": "gdb"},
                    ]
                )
            )

        assert (
            "wraps. List 'iterations' last, or give 'gdb' a services list naming "
            "server, tester and give 'strace' a services list naming server, "
            "tester [type="
        ) in str(raised.value)

    def test_a_flag_the_later_environment_does_not_read_is_ignored(self):
        data = _test_with_execution_environments(
            [
                {"type": "iterations", "iterations": 3},
                {"type": "strace", "services": ["server", "tester"]},
            ]
        )
        data["services"]["server"]["implementation"]["debug_compatible"] = False

        test = TestConfig(**data)

        assert test.execution_environment[1].services == ["server", "tester"]

    # The three tests below are controls against an over-broad check: they
    # also pass with the order check removed.

    def test_iterations_listed_last_is_kept(self):
        """Control: passes without the order check."""
        test = TestConfig(
            **_test_with_execution_environments(
                [{"type": "strace"}, {"type": "iterations", "iterations": 3}]
            )
        )

        assert [entry.type for entry in test.execution_environment] == [
            "strace",
            "iterations",
        ]

    def test_an_environment_after_iterations_naming_every_service_is_kept(self):
        """Control: passes without the order check."""
        test = TestConfig(
            **_test_with_execution_environments(
                [
                    {"type": "iterations", "iterations": 3},
                    {"type": "strace", "services": ["server", "tester"]},
                ]
            )
        )

        assert test.execution_environment[1].services == ["server", "tester"]

    def test_an_iut_only_environment_after_iterations_on_the_iuts_is_kept(self):
        """Control: passes without the order check."""
        test = TestConfig(
            **_test_with_execution_environments(
                [
                    {"type": "iterations", "iterations": 3, "services": ["server"]},
                    {"type": "strace"},
                ]
            )
        )

        assert [entry.type for entry in test.execution_environment] == [
            "iterations",
            "strace",
        ]

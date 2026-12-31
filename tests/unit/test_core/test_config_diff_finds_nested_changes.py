"""ConfigSummarizer.diff_configs names a change inside a nested section.

When both sides of a key are dicts, the diff recurses into them and reports only
the inner keys that changed, were added or were removed, under the outer key's
name. The experiment builder's auto-fix only ever changes the top-level
``tests`` key, so these cases are driven here directly.
"""

import pytest

from panther.core.utils import ConfigSummarizer

NESTED_CASES = [
    pytest.param(
        {"service": {"timeout": 60, "port": 1}},
        {"service": {"timeout": 60, "port": 2}},
        "Config changes: Config: service(port(old=1, new=2))",
        id="changed_inner_value",
    ),
    pytest.param(
        {"service": {"port": 1}},
        {"service": {"port": 1, "host": "h"}},
        "Config changes: Config: service(host(added=h))",
        id="added_inner_key",
    ),
    pytest.param(
        {"service": {"port": 1, "host": "h"}},
        {"service": {"port": 1}},
        "Config changes: Config: service(host(removed=h))",
        id="removed_inner_key",
    ),
]


@pytest.mark.parametrize("old, new, expected", NESTED_CASES)
def test_a_nested_change_is_reported_under_its_section(old, new, expected):
    """Only the inner key that differs appears, inside its section's name."""
    assert ConfigSummarizer.diff_configs(old, new) == expected


def test_equal_nested_sections_report_no_change():
    """Equal nested sections give the no-change line."""
    old = {"service": {"port": 1, "host": "h"}}
    new = {"service": {"port": 1, "host": "h"}}

    assert ConfigSummarizer.diff_configs(old, new) == "No configuration changes"

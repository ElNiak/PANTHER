"""A tester manager without an implementation name is not a formal tester.

``is_formal_verification_tester`` reads ``implementation_name``. Every manager the
plugin factory builds has one, but a manager built by hand may carry ``None``;
the check then answers False instead of failing on ``None.lower()``.

The mixin is abstract, so the stub is a plain class that borrows the mixin's
check: only the name check is exercised.
"""

import pytest

from panther.plugins.services.testers.tester_service_manager_mixin import (
    TesterServiceManagerMixin,
)


class NamedTester:
    """A tester manager stub that carries an implementation name and the check."""

    is_formal_verification_tester = (
        TesterServiceManagerMixin.is_formal_verification_tester
    )

    def __init__(self, implementation_name):
        """Store the name the borrowed check reads.

        Args:
            implementation_name: The name ``is_formal_verification_tester`` reads.
        """
        self.implementation_name = implementation_name


def test_a_tester_without_a_name_is_not_formal():
    """A ``None`` implementation name reads as not formal."""
    assert NamedTester(None).is_formal_verification_tester() is False


@pytest.mark.parametrize(
    ("name", "formal"),
    [
        ("panther_ivy", True),
        ("Panther_Ivy", True),
        ("formal_checker", True),
        ("picoquic", False),
    ],
)
def test_a_named_tester_is_judged_by_its_name(name, formal):
    """A name with "ivy" or "formal" in it, in any case, reads as formal."""
    assert NamedTester(name).is_formal_verification_tester() is formal

"""``run_tests`` counts the tests that passed and the tests that failed.

Beside its return value, which says whether any test passed, ``run_tests``
leaves the run's counts on the manager as ``passed_test_count`` and
``failed_test_count``, so a caller can tell a run in which every test passed
from one in which some failed.  A test case that returns False or raises is
counted failed.  Each run starts its counts from zero.
"""

from types import SimpleNamespace

import pytest


class _Case:
    """A test case that passes, returns False, or raises."""

    def __init__(self, name, test_dir, result=True, error=None):
        self.test_config = SimpleNamespace(name=name)
        self.test_experiment_dir = test_dir
        self.result = result
        self.error = error

    def run(self):
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def manager(real_experiment_manager):
    """Return a real manager that runs its test cases, with no collector."""
    real_experiment_manager.dry_run = False
    real_experiment_manager.metrics_collector = None
    return real_experiment_manager


def test_a_new_manager_counts_no_test(manager):
    """Before any run, both counts are zero."""
    assert (manager.passed_test_count, manager.failed_test_count) == (0, 0)


def test_a_run_with_one_passing_and_one_raising_test_counts_both(manager, tmp_path):
    """One test passes and one raises: the run passed, with one of each."""
    manager.test_cases = [
        _Case("passing", tmp_path / "passing"),
        _Case("raising", tmp_path / "raising", error=RuntimeError("run failed")),
    ]

    assert manager.run_tests() is True
    assert (manager.passed_test_count, manager.failed_test_count) == (1, 1)


def test_a_run_in_which_no_test_passed_counts_each_failure(manager, tmp_path):
    """A test whose analysis fails and a test that raises are both failures."""
    manager.test_cases = [
        _Case("analysis failed", tmp_path / "analysis", result=False),
        _Case("raising", tmp_path / "raising", error=RuntimeError("run failed")),
    ]

    assert manager.run_tests() is False
    assert (manager.passed_test_count, manager.failed_test_count) == (0, 2)


def test_a_second_run_counts_only_its_own_tests(manager, tmp_path):
    """The counts of an earlier run do not carry over to the next."""
    manager.test_cases = [
        _Case("passing", tmp_path / "passing"),
        _Case("raising", tmp_path / "raising", error=RuntimeError("run failed")),
    ]
    manager.run_tests()
    manager.test_cases = [_Case("again", tmp_path / "again")]

    assert manager.run_tests() is True
    assert (manager.passed_test_count, manager.failed_test_count) == (1, 0)

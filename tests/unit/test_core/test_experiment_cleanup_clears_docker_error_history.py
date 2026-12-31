"""Cleanup clears the Docker builder's fast-fail error history.

``DockerBuilder`` is a process singleton, so in a long-lived process (the
webapp) its fast-fail handler would carry one experiment's Docker errors into
the next one's cascade window. The real ``cleanup`` of a real
``ExperimentManager``, with the Docker daemon mocked, clears that history
right after it gets the builder.
"""

from panther.core.docker_builder.docker_builder import DockerBuilder


def test_cleanup_leaves_the_builder_with_an_empty_error_history(
    real_experiment_manager,
):
    """An error the builder recorded before cleanup is gone after it."""
    builder = DockerBuilder.get_instance()
    builder.fast_fail_handler.handle_error(RuntimeError("stale build error"))
    assert builder.fast_fail_handler.error_count == 1

    real_experiment_manager.cleanup()

    assert DockerBuilder.get_instance() is builder
    assert builder.fast_fail_handler.error_history == []
    assert builder.fast_fail_handler.error_count == 0
    assert builder.fast_fail_handler.critical_error is None
    assert real_experiment_manager.fast_fail_handler.error_count == 0

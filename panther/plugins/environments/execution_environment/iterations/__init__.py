"""Execution environment that repeats a service's command in its container.

A wrapper script runs the command a configurable number of times within one run
of the test, and can write a summary: how many iterations ran and failed, and
their minimum, mean and maximum duration. To replay the whole test, each time
with new services, set the test's own ``iterations`` instead.

See `IterationsConfig` for all configuration options.
"""

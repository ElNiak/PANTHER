"""Performance benchmarks and stress tests for execution environment plugins.

Tests setup performance, memory usage, scalability, and behavior under extreme loads.
Provides metrics for:
- Environment setup time scaling
- Command generation performance
- Memory consumption patterns
- Concurrent execution performance
- File registration throughput
- Configuration processing speed

Setup time is bounded only relative to itself (setting up 100 services takes
under 20 times what 10 take) and by the stress cases' hang guards; no case
holds it to a host-specific budget. The throughput floors and the hang guards
stay, with wide margins, so a much slower or heavily loaded host can still
fail them. Every measured time is recorded with record_property, which writes
it to a junit file only when pytest is given --junitxml.
"""

import gc
import shutil
import statistics
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List
from unittest.mock import Mock

import psutil
import pytest

from panther.config.core.models import (
    ImplementationConfig,
    ImplementationType,
    ProtocolRole,
)

# Import core components
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.command_generation_utils import (
    OutputFileManager,
    WrapperCommandGenerator,
    create_execution_environment_builder,
)
from panther.plugins.environments.execution_environment.gperf_cpu.config_schema import (
    GperfCpuConfig,
)
from panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu import (
    GperfCpuEnvironment,
)
from panther.plugins.environments.execution_environment.gperf_heap.config_schema import (
    GperfHeapConfig,
)
from panther.plugins.environments.execution_environment.gperf_heap.gperf_heap import (
    GperfHeapEnvironment,
)
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (
    HelgrindEnvironment,
)
from panther.plugins.environments.execution_environment.iterations.config_schema import (
    IterationsConfig,
)
from panther.plugins.environments.execution_environment.iterations.iterations import (
    IterationsEnvironment,
)
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (
    MemcheckEnvironment,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)

# Import execution environment components
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)
from panther.plugins.services.services_interface import IServiceManager

TIMESTAMP = "20250101_120000"


class PerformanceTimer:
    """Context manager for timing operations."""

    def __init__(self, operation_name: str):
        self.operation_name = operation_name
        self.start_time = None
        self.end_time = None
        self.duration = None

    def __enter__(self):
        """Collect garbage, then start the clock."""
        gc.collect()  # Clean up before timing
        self.start_time = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Stop the clock and record the duration."""
        self.end_time = time.perf_counter()
        self.duration = self.end_time - self.start_time


class MemoryMonitor:
    """Monitor memory usage during operations."""

    def __init__(self):
        self.process = psutil.Process()
        self.initial_memory = None
        self.peak_memory = None
        self.final_memory = None

    def start(self):
        """Start monitoring memory."""
        gc.collect()
        self.initial_memory = self.process.memory_info().rss / 1024 / 1024  # MB
        self.peak_memory = self.initial_memory

    def update_peak(self):
        """Update peak memory usage."""
        current_memory = self.process.memory_info().rss / 1024 / 1024  # MB
        if current_memory > self.peak_memory:
            self.peak_memory = current_memory

    def stop(self):
        """Stop monitoring and return metrics."""
        gc.collect()
        self.final_memory = self.process.memory_info().rss / 1024 / 1024  # MB
        return {
            "initial_mb": self.initial_memory,
            "peak_mb": self.peak_memory,
            "final_mb": self.final_memory,
            "increase_mb": self.final_memory - self.initial_memory,
            "peak_increase_mb": self.peak_memory - self.initial_memory,
        }


TIMESTAMP_PLACEHOLDER = "<timestamp>"


class SetupRecorder:
    """Record the output files an environment registers and its command changes.

    Each registration is kept as (file type, service name, path) and each
    command change as (service name, modification kind, commands). The setup's
    timestamp is replaced by a placeholder in paths and commands, so setups
    run with different timestamps record the same entries.
    """

    def __init__(self, timestamp=TIMESTAMP):
        self.timestamp = timestamp
        self.registrations = []
        self.modify_calls = []

    def attach(self, env):
        """Replace the environment's output registration and command modification.

        Args:
            env: The execution environment to record.
        """
        env.register_output_file = self.register_output_file
        env.modify_service_commands = self.modify_service_commands

    def _normalise(self, text):
        """Replace the setup's timestamp in the text by a placeholder."""
        return text.replace(self.timestamp, TIMESTAMP_PLACEHOLDER)

    def register_output_file(
        self,
        output_type,
        file_path,
        service_name=None,
        description=None,
        is_primary=True,
    ):
        """Record the registered file's type, its service and its path."""
        self.registrations.append(
            (output_type, service_name, self._normalise(file_path))
        )

    def modify_service_commands(self, service, modification_type, modifications):
        """Record the service, the kind of modification and its commands.

        Returns:
            A result that reports the modification applied.
        """
        recorded_commands = tuple(
            (key, tuple(self._normalise(command) for command in command_list))
            for key, command_list in sorted(modifications.items())
        )
        self.modify_calls.append(
            (service.service_name, modification_type, recorded_commands)
        )
        return {"success": True}


def create_mock_services(
    count: int, prefix: str = "performance_service_"
) -> List[Mock]:
    """Create mock services that every execution environment wraps.

    Each service carries a service_config_to_test that holds only an
    implementation, a real ImplementationConfig of an IUT that allows gperf
    profiling: reading or setting any other attribute, a misspelled one
    included, raises AttributeError instead of passing silently.

    Args:
        count: How many services to create.
        prefix: The start of each service's name, followed by its index.

    Returns:
        The mock service managers; even indexes are servers, odd ones clients.
    """
    services = []
    for i in range(count):
        service = Mock(spec=IServiceManager)
        service.service_name = f"{prefix}{i:04d}"
        service.role = ProtocolRole.SERVER if i % 2 == 0 else ProtocolRole.CLIENT
        service.run_cmd = {"pre_run_cmds": [], "post_run_cmds": []}
        service.environments = {}
        service.service_config_to_test = Mock(spec_set=["implementation"])
        service.service_config_to_test.implementation = ImplementationConfig(
            name="performance_iut",
            type=ImplementationType.IUT,
            gperf_compatible=True,
        )
        services.append(service)
    return services


def make_environment(env_class, config, env_sub_type, output_dir, timestamp=TIMESTAMP):
    """Build an environment whose registrations and command changes are recorded.

    Args:
        env_class: The execution environment class.
        config: The environment's configuration.
        env_sub_type: The environment's sub-type name.
        output_dir: The directory the environment writes to.
        timestamp: The timestamp the setup will name its files with, which the
            recorder replaces by a placeholder.

    Returns:
        Tuple of the environment and the SetupRecorder attached to it.
    """
    env = env_class(
        env_config_to_test=config,
        output_dir=output_dir,
        env_type="execution",
        env_sub_type=env_sub_type,
        event_manager=EventManager(),
    )
    recorder = SetupRecorder(timestamp)
    recorder.attach(env)
    return env, recorder


def time_setup(env, services, timestamp=TIMESTAMP):
    """Set the environment up for the services and return how long it took.

    Args:
        env: The execution environment.
        services: The service managers to set it up for.
        timestamp: The timestamp the setup names its files with.

    Returns:
        The setup's duration in seconds.
    """
    with PerformanceTimer("environment_setup") as timer:
        env._setup_plugin_specific_environment(services, timestamp)
    return timer.duration


def assert_each_service_gets_what_one_service_gets(
    env_class, config, env_sub_type, output_dir, services, recorder
):
    """Assert that a setup for N services matches N one-service setups.

    Each of the N services registers the file types a one-service setup
    registers, each as many times, and has its commands modified as many
    times as the one-service setup's service; no file is registered and no
    command modified for another service.

    The one-service setup is given the first mock service, a server. That
    baseline holds for clients too while no environment registers files that
    depend on the service's role.

    Args:
        env_class: The execution environment class.
        config: The environment's configuration.
        env_sub_type: The environment's sub-type name.
        output_dir: The directory the environment writes to.
        services: The services the recorded setup was given.
        recorder: The SetupRecorder of the N-service setup.
    """
    env, one = make_environment(env_class, config, env_sub_type, output_dir)
    time_setup(env, create_mock_services(1))
    one_service_types = Counter(file_type for file_type, _, _ in one.registrations)
    assert one_service_types, f"{env_class.__name__} registered no output file"
    assert one.modify_calls, f"{env_class.__name__} modified no command"

    types_by_service = {service.service_name: Counter() for service in services}
    for file_type, service_name, _ in recorder.registrations:
        assert (
            service_name in types_by_service
        ), f"{env_class.__name__} registered {file_type} for unknown {service_name}"
        types_by_service[service_name][file_type] += 1
    for service_name, file_types in types_by_service.items():
        assert file_types == one_service_types, (
            f"{env_class.__name__} registered {dict(file_types)} for "
            f"{service_name}, {dict(one_service_types)} for one service"
        )
    modified = Counter(service_name for service_name, _, _ in recorder.modify_calls)
    expected = Counter({name: len(one.modify_calls) for name in types_by_service})
    assert modified == expected, (
        f"{env_class.__name__} modified commands {dict(modified)} times by "
        f"service, {len(one.modify_calls)} times for one service"
    )


class TestExecutionEnvironmentSetupPerformance:
    """Performance tests for environment setup operations."""

    @pytest.fixture
    def temp_output_dir(self):
        """Create temporary directory for performance tests."""
        temp_dir = tempfile.mkdtemp(prefix="perf_test_")
        yield temp_dir
        shutil.rmtree(temp_dir, ignore_errors=True)

    @pytest.mark.parametrize("service_count", [1, 5, 10, 25, 50, 100])
    def test_strace_environment_setup_scaling(
        self, temp_output_dir, record_property, service_count
    ):
        """Test StraceEnvironment setup performance scaling with service count."""
        config = StraceConfig(trace_system_calls=True)
        services = create_mock_services(service_count)

        # Initialize environment, recording its registrations and modifications
        strace_env, recorder = make_environment(
            StraceEnvironment, config, "strace", temp_output_dir
        )

        # Measure setup performance
        memory_monitor = MemoryMonitor()
        memory_monitor.start()

        setup_time = time_setup(strace_env, services)

        memory_metrics = memory_monitor.stop()
        record_property("setup_time_s", setup_time)

        # Should process all services, each as a lone service would be
        assert_each_service_gets_what_one_service_gets(
            StraceEnvironment, config, "strace", temp_output_dir, services, recorder
        )
        # Every service gets its trace log, whatever the one-service run does
        traced_services = {
            service_name
            for file_type, service_name, _ in recorder.registrations
            if file_type == "strace_log"
        }
        assert traced_services == {service.service_name for service in services}

        # Memory usage should be reasonable
        memory_per_service = (
            memory_metrics["increase_mb"] / service_count if service_count > 0 else 0
        )
        assert (
            memory_per_service < 1.0
        ), f"Memory usage too high: {memory_per_service:.2f}MB per service"

        # Log performance metrics for analysis
        print(f"\nPerformance metrics for {service_count} services:")
        print(
            f"  Setup time: {setup_time:.3f}s ({setup_time/service_count*1000:.2f}ms per service)"
        )
        print(f"  Memory increase: {memory_metrics['increase_mb']:.2f}MB")
        print(f"  Peak memory: {memory_metrics['peak_mb']:.2f}MB")

    def test_strace_setup_time_grows_linearly(self, temp_output_dir, record_property):
        """Setting strace up for 100 services takes under 20 times what 10 take.

        Each service count is timed three times and its fastest run kept, so a
        slow moment on a loaded host does not decide the bound. The timings run
        100, 10, 100, 10, 10, 100 services: starting and ending with 100, so
        load that rises once or falls once during the case leaves the first or
        the last 100-service timing unslowed, and can lower the ratio but not
        raise it. A short burst slows one timing, and each count's fastest is
        kept.
        """

        def setup_duration(service_count):
            env, _ = make_environment(
                StraceEnvironment,
                StraceConfig(trace_system_calls=True),
                "strace",
                temp_output_dir,
            )
            return time_setup(env, create_mock_services(service_count))

        durations = {10: [], 100: []}
        for service_count in (100, 10, 100, 10, 10, 100):
            durations[service_count].append(setup_duration(service_count))
        ten_services = min(durations[10])
        hundred_services = min(durations[100])
        record_property("setup_time_10_services_s", ten_services)
        record_property("setup_time_100_services_s", hundred_services)

        assert hundred_services < 20 * ten_services, (
            f"Setup does not grow linearly: {hundred_services:.3f}s for 100 "
            f"services against {ten_services:.3f}s for 10"
        )

    @pytest.mark.parametrize(
        "env_class,config_class",
        [
            (StraceEnvironment, StraceConfig),
            (GperfCpuEnvironment, GperfCpuConfig),
            (GperfHeapEnvironment, GperfHeapConfig),
            (HelgrindEnvironment, HelgrindConfig),
            (MemcheckEnvironment, MemcheckConfig),
            (IterationsEnvironment, IterationsConfig),
        ],
    )
    def test_individual_environment_performance_comparison(
        self, temp_output_dir, record_property, env_class, config_class
    ):
        """Compare setup performance across different environment types.

        Each environment must also give every service what it gives one
        service, so a setup that wraps nothing fails.
        """
        service_count = 20
        services = create_mock_services(service_count)
        env_sub_type = env_class.__name__.lower()

        # Create configuration
        if config_class == IterationsConfig:
            config = config_class(iterations=3)  # Multiple iterations for testing
        else:
            config = config_class()

        # Initialize environment, recording its registrations and modifications
        env, recorder = make_environment(
            env_class, config, env_sub_type, temp_output_dir
        )

        # Measure performance
        memory_monitor = MemoryMonitor()
        memory_monitor.start()

        setup_time = time_setup(env, services)

        memory_metrics = memory_monitor.stop()

        # Collect metrics
        commands_generated = sum(
            len(command_list)
            for _, _, commands in recorder.modify_calls
            for key, command_list in commands
            if key == "pre_run_cmds"
        )
        metrics = {
            "environment": env_class.__name__,
            "setup_time": setup_time,
            "services_processed": service_count,
            "register_calls": len(recorder.registrations),
            "modify_calls": len(recorder.modify_calls),
            "commands_generated": commands_generated,
            "memory_increase_mb": memory_metrics["increase_mb"],
            "time_per_service_ms": (setup_time / service_count) * 1000,
            "memory_per_service_mb": (
                memory_metrics["increase_mb"] / service_count
                if service_count > 0
                else 0
            ),
        }

        # Times are reported, not bounded: the time a setup takes depends on
        # the host and its load
        record_property("setup_time_s", metrics["setup_time"])
        record_property("time_per_service_ms", metrics["time_per_service_ms"])

        # Memory usage should be reasonable for all environments
        assert (
            metrics["memory_per_service_mb"] < 0.5
        ), f"{env_class.__name__} memory usage too high: {metrics['memory_per_service_mb']:.3f}MB per service"

        # Should process all services, each as a lone service would be
        assert_each_service_gets_what_one_service_gets(
            env_class, config, env_sub_type, temp_output_dir, services, recorder
        )

        print(f"\n{env_class.__name__} Performance:")
        print(f"  Time per service: {metrics['time_per_service_ms']:.2f}ms")
        print(f"  Memory per service: {metrics['memory_per_service_mb']:.3f}MB")
        print(f"  Commands generated: {metrics['commands_generated']}")


class TestCommandGenerationPerformance:
    """Performance tests for command generation utilities."""

    def test_output_file_manager_throughput(self, record_property):
        """Test OutputFileManager file registration throughput."""
        mock_callback = Mock()
        manager = OutputFileManager(mock_callback)

        file_count = 1000
        service_names = [f"service_{i:04d}" for i in range(100)]  # 100 services
        file_types = ["profile", "trace", "log", "output", "summary"]

        memory_monitor = MemoryMonitor()
        memory_monitor.start()

        with PerformanceTimer("file_registration_throughput") as timer:
            for i in range(file_count):
                service_name = service_names[i % len(service_names)]
                file_type = file_types[i % len(file_types)]
                file_path = f"/app/logs/{service_name}_{file_type}_{i:06d}.out"

                manager.register_output_file(
                    file_type=file_type,
                    file_path=file_path,
                    service_name=service_name,
                    description=f"Performance test file {i}",
                )

                # Update memory monitoring periodically
                if i % 100 == 0:
                    memory_monitor.update_peak()

        memory_metrics = memory_monitor.stop()
        record_property("registration_time_s", timer.duration)

        # Performance metrics
        files_per_second = file_count / timer.duration
        time_per_file_us = (timer.duration / file_count) * 1_000_000  # microseconds

        # Performance assertions
        assert (
            files_per_second > 500
        ), f"File registration too slow: {files_per_second:.1f} files/sec"
        assert (
            time_per_file_us < 2000
        ), f"Time per file too high: {time_per_file_us:.1f}μs"
        assert (
            memory_metrics["increase_mb"] < 50
        ), f"Memory increase too high: {memory_metrics['increase_mb']:.1f}MB"

        # Every registration reached the environment's callback
        assert mock_callback.call_count == file_count

        print("\nFile Manager Performance:")
        print(
            f"  Registration: {files_per_second:.1f} files/sec ({time_per_file_us:.1f}μs per file)"
        )
        print(f"  Memory usage: {memory_metrics['increase_mb']:.1f}MB")

    def test_wrapper_command_generator_performance(self, record_property):
        """Test WrapperCommandGenerator command generation performance."""
        generator = WrapperCommandGenerator()

        command_count = 500
        service_names = [f"service_{i:03d}" for i in range(50)]
        environment_names = ["strace", "gperf_cpu", "memcheck", "helgrind"]

        commands_generated = []
        memory_monitor = MemoryMonitor()
        memory_monitor.start()

        # Test post-processing command generation
        with PerformanceTimer("post_processing_generation") as timer:
            for i in range(command_count):
                service_name = service_names[i % len(service_names)]
                env_name = environment_names[i % len(environment_names)]

                command = generator.generate_post_processing_command(
                    input_file=f"/tmp/{service_name}.raw",
                    output_file=f"/tmp/{service_name}.processed",
                    processing_command=f"process_{env_name} /tmp/{service_name}.raw > /tmp/{service_name}.processed",
                    service_name=service_name,
                    description=f"{env_name} post-processing",
                )

                commands_generated.append(command)

                # Update memory monitoring
                if i % 50 == 0:
                    memory_monitor.update_peak()

        memory_metrics = memory_monitor.stop()
        record_property("generation_time_s", timer.duration)

        # Performance metrics
        commands_per_second = command_count / timer.duration
        time_per_command_us = (timer.duration / command_count) * 1_000_000

        # Performance assertions
        assert (
            commands_per_second > 200
        ), f"Command generation too slow: {commands_per_second:.1f} commands/sec"
        assert (
            time_per_command_us < 5000
        ), f"Time per command too high: {time_per_command_us:.1f}μs"
        assert (
            memory_metrics["increase_mb"] < 20
        ), f"Memory increase too high: {memory_metrics['increase_mb']:.1f}MB"

        # Verify all commands were generated successfully
        assert len(commands_generated) == command_count
        for cmd in commands_generated:
            assert isinstance(cmd, str)
            assert len(cmd) > 0

        print("\nPost-processing Command Generation Performance:")
        print(
            f"  Generation: {commands_per_second:.1f} commands/sec ({time_per_command_us:.1f}μs per command)"
        )
        print(f"  Memory usage: {memory_metrics['increase_mb']:.1f}MB")
        print(
            f"  Average command length: {statistics.mean(len(cmd) for cmd in commands_generated):.1f} chars"
        )


class TestConcurrentExecutionEnvironmentPerformance:
    """Performance tests for concurrent environment operations."""

    @pytest.fixture
    def temp_output_dir(self):
        """Create temporary directory."""
        temp_dir = tempfile.mkdtemp(prefix="concurrent_perf_test_")
        yield temp_dir
        shutil.rmtree(temp_dir, ignore_errors=True)

    def test_concurrent_environment_setup_performance(
        self, temp_output_dir, record_property
    ):
        """Environments set up in threads record what each records set up alone.

        Two environments of each class, whose services have different names
        and whose configs give different commands, are each set up once alone,
        then all are set up again concurrently, one thread each. A setup in a
        thread must register the same output files and make the same command
        changes as the same setup alone, with the setup's timestamp replaced
        by a placeholder. The times are reported, not bounded: under the GIL a
        thread's elapsed time includes its waits for the other threads.
        """
        services_per_env = 25

        # Each class's second config differs from its first in an option that
        # reaches the commands, so a setup that reads the other environment's
        # config records other commands than it does alone
        env_kinds = [
            (StraceEnvironment, StraceConfig, {}, {"string_limit": 64}, "strace"),
            (
                GperfCpuEnvironment,
                GperfCpuConfig,
                {},
                {"sampling_frequency": 250},
                "gperf_cpu",
            ),
            (
                MemcheckEnvironment,
                MemcheckConfig,
                {},
                {"track_origins": True},
                "memcheck",
            ),
            (
                IterationsEnvironment,
                IterationsConfig,
                {"iterations": 5},
                {"iterations": 7},
                "iterations",
            ),
        ]
        env_configs = [
            (f"{env_name}_{copy}", env_class, config_class, config_args, env_name)
            for env_class, config_class, first, second, env_name in env_kinds
            for copy, config_args in (("first", first), ("second", second))
        ]

        def setup_environment(env_config_tuple):
            """Setup single environment (for threading)."""
            label, env_class, config_class, config_args, env_name = env_config_tuple
            thread_id = threading.get_ident()
            timestamp = f"20250101_{thread_id}"

            # Initialize environment, recording its registrations and modifications
            env, recorder = make_environment(
                env_class,
                config_class(**config_args),
                env_name,
                temp_output_dir,
                timestamp,
            )

            # Time the setup
            setup_time = time_setup(
                env,
                create_mock_services(services_per_env, prefix=f"{label}_service_"),
                timestamp,
            )

            return {
                "environment": label,
                "thread_id": thread_id,
                "setup_time": setup_time,
                "recorder": recorder,
            }

        # Set each environment up alone first
        alone = {}
        for env_config in env_configs:
            result = setup_environment(env_config)
            alone[result["environment"]] = result

        memory_monitor = MemoryMonitor()
        memory_monitor.start()

        # Execute concurrent setups, one thread each, so the two environments of
        # a class run together and contend for any state their class shares,
        # however many CPUs the host has
        with PerformanceTimer("concurrent_environment_setup") as timer:
            with ThreadPoolExecutor(max_workers=len(env_configs)) as executor:
                # Submit all environment setups
                futures = [
                    executor.submit(setup_environment, config) for config in env_configs
                ]

                # Collect results
                results = []
                for future in as_completed(futures):
                    result = future.result()
                    results.append(result)

        memory_metrics = memory_monitor.stop()
        record_property("concurrent_wall_time_s", timer.duration)

        # Every environment was set up in a thread
        assert sorted(r["environment"] for r in results) == sorted(alone)

        # A setup in a thread records what the same setup records alone
        for result in results:
            env_name = result["environment"]
            threaded = result["recorder"]
            solo = alone[env_name]["recorder"]
            record_property(f"{env_name}_threaded_setup_time_s", result["setup_time"])
            record_property(
                f"{env_name}_alone_setup_time_s", alone[env_name]["setup_time"]
            )

            assert solo.modify_calls, f"{env_name} modified no command"
            assert Counter(threaded.registrations) == Counter(
                solo.registrations
            ), f"{env_name} registered other output files in a thread"
            assert Counter(threaded.modify_calls) == Counter(
                solo.modify_calls
            ), f"{env_name} made other command changes in a thread"

        print("\nConcurrent Environment Setup Performance:")
        print(f"  Total time: {timer.duration:.3f}s")
        for result in results:
            print(
                f"  {result['environment']}: {result['setup_time']:.3f}s in a thread, "
                f"{alone[result['environment']]['setup_time']:.3f}s alone"
            )
        print(f"  Total services processed: {services_per_env * len(results)}")
        print(f"  Memory usage: {memory_metrics['increase_mb']:.1f}MB")

    def test_environment_builder_concurrent_usage(
        self, temp_output_dir, record_property
    ):
        """Test ExecutionEnvironmentCommandBuilder under concurrent usage."""
        num_threads = 4
        operations_per_thread = 100

        def worker_thread(thread_id):
            """Worker thread for concurrent builder usage."""
            results = {
                "files_registered": 0,
                "commands_added": 0,
                "builds_completed": 0,
            }

            for i in range(operations_per_thread):
                # Create mock service
                service = Mock(spec=IServiceManager)
                service.service_name = f"thread_{thread_id}_service_{i}"
                service.role = ProtocolRole.SERVER
                service.run_cmd = {"pre_run_cmds": []}
                service.environments = {}

                # Create builder
                mock_callback = Mock()
                builder = create_execution_environment_builder(
                    service=service,
                    environment_name=f"test_env_{thread_id}",
                    timestamp=f"20250101_{thread_id:02d}{i:04d}",
                    register_output_callback=mock_callback,
                )

                # Add various operations
                builder.register_output_file("test", "out", "Test output")
                results["files_registered"] += 1

                builder.add_wrapper_command(
                    main_command_wrapper=f"test_wrapper_{i}",
                    description=f"Test wrapper {i}",
                )
                results["commands_added"] += 1

                # Mock command modifier
                def mock_modifier(*args):
                    return {"success": True}

                builder.build_and_apply(mock_modifier)
                results["builds_completed"] += 1

            return results

        memory_monitor = MemoryMonitor()
        memory_monitor.start()

        # Execute concurrent builder operations
        with PerformanceTimer("concurrent_builder_usage") as timer:
            with ThreadPoolExecutor(max_workers=num_threads) as executor:
                futures = [
                    executor.submit(worker_thread, i) for i in range(num_threads)
                ]
                thread_results = [future.result() for future in as_completed(futures)]

        memory_metrics = memory_monitor.stop()
        record_property("concurrent_builder_time_s", timer.duration)

        # Aggregate results
        total_files = sum(r["files_registered"] for r in thread_results)
        total_commands = sum(r["commands_added"] for r in thread_results)
        total_builds = sum(r["builds_completed"] for r in thread_results)

        expected_total = num_threads * operations_per_thread

        # Verify all operations completed successfully
        assert total_files == expected_total
        assert total_commands == expected_total
        assert total_builds == expected_total

        # Performance metrics
        operations_per_second = (
            total_files + total_commands + total_builds
        ) / timer.duration

        assert (
            operations_per_second > 500
        ), f"Builder operations too slow: {operations_per_second:.1f} ops/sec"
        assert (
            memory_metrics["increase_mb"] < 100
        ), f"Memory usage too high: {memory_metrics['increase_mb']:.1f}MB"

        print("\nConcurrent Builder Usage Performance:")
        print(f"  Operations per second: {operations_per_second:.1f}")
        print(f"  Total operations: {total_files + total_commands + total_builds}")
        print(f"  Memory usage: {memory_metrics['increase_mb']:.1f}MB")


@pytest.mark.stress
class TestExecutionEnvironmentStressTests:
    """Stress tests for execution environments under extreme loads."""

    @pytest.fixture
    def temp_output_dir(self):
        """Create temporary directory."""
        temp_dir = tempfile.mkdtemp(prefix="stress_test_")
        yield temp_dir
        shutil.rmtree(temp_dir, ignore_errors=True)

    @pytest.mark.slow
    def test_large_scale_service_processing(self, temp_output_dir, record_property):
        """Stress test with very large number of services."""
        service_count = 500  # Large number of services
        config = StraceConfig()

        # Create large number of services
        services = create_mock_services(service_count)

        # Initialize environment, recording its registrations and modifications
        strace_env, recorder = make_environment(
            StraceEnvironment, config, "strace", temp_output_dir
        )

        # Track memory while the files are registered
        memory_snapshots = []

        def register_and_sample_memory(*args, **kwargs):
            recorder.register_output_file(*args, **kwargs)
            # Monitor memory every 50 operations
            if len(recorder.registrations) % 50 == 0:
                current_memory = psutil.Process().memory_info().rss / 1024 / 1024
                memory_snapshots.append(current_memory)

        strace_env.register_output_file = register_and_sample_memory

        memory_monitor = MemoryMonitor()
        memory_monitor.start()

        # Execute stress test
        total_time = time_setup(strace_env, services)

        memory_metrics = memory_monitor.stop()
        record_property("setup_time_s", total_time)

        # Verify all services were processed, each as a lone service would be
        assert_each_service_gets_what_one_service_gets(
            StraceEnvironment, config, "strace", temp_output_dir, services, recorder
        )

        # Performance requirements for large scale
        time_per_service = (total_time / service_count) * 1000  # ms

        assert total_time < 30.0, f"Large scale processing too slow: {total_time:.1f}s"
        assert (
            time_per_service < 60.0
        ), f"Time per service too high: {time_per_service:.1f}ms"

        # Memory should not grow excessively
        assert (
            memory_metrics["increase_mb"] < 200
        ), f"Memory usage too high: {memory_metrics['increase_mb']:.1f}MB"

        # Memory growth should be roughly linear, not exponential
        if len(memory_snapshots) > 1:
            memory_growth_rate = (memory_snapshots[-1] - memory_snapshots[0]) / len(
                memory_snapshots
            )
            assert (
                memory_growth_rate < 2.0
            ), f"Memory growth too steep: {memory_growth_rate:.2f}MB per 50 services"

        print("\nLarge Scale Stress Test Results:")
        print(f"  Services processed: {service_count}")
        print(f"  Total time: {total_time:.1f}s ({time_per_service:.1f}ms per service)")
        print(f"  Memory usage: {memory_metrics['increase_mb']:.1f}MB")
        print(f"  Peak memory: {memory_metrics['peak_mb']:.1f}MB")

    @pytest.mark.slow
    def test_memory_intensive_environment_combination(
        self, temp_output_dir, record_property
    ):
        """Stress test with multiple memory-intensive environments."""
        service_count = 100
        services = create_mock_services(service_count)

        # Create multiple environments
        environments = [
            (StraceEnvironment, StraceConfig(), "strace"),
            (GperfCpuEnvironment, GperfCpuConfig(), "gperf_cpu"),
            (GperfHeapEnvironment, GperfHeapConfig(), "gperf_heap"),
            (MemcheckEnvironment, MemcheckConfig(), "memcheck"),
            (HelgrindEnvironment, HelgrindConfig(), "helgrind"),
            (IterationsEnvironment, IterationsConfig(iterations=10), "iterations"),
        ]

        memory_monitor = MemoryMonitor()
        memory_monitor.start()

        total_operations = 0
        environment_times = []

        with PerformanceTimer("memory_intensive_combination") as timer:
            for env_class, config, env_name in environments:
                event_manager = EventManager()

                env = env_class(
                    env_config_to_test=config,
                    output_dir=temp_output_dir,
                    env_type="execution",
                    env_sub_type=env_name,
                    event_manager=event_manager,
                )

                # Track operations
                ops = {"register": 0, "modify": 0}

                def make_counters(ops_dict):
                    def mock_register(*args, **kwargs):
                        ops_dict["register"] += 1

                    def mock_modify(*args):
                        ops_dict["modify"] += 1
                        return {"success": True}

                    return mock_register, mock_modify

                reg_func, mod_func = make_counters(ops)
                env.register_output_file = reg_func
                env.modify_service_commands = mod_func

                # Setup environment
                env_start = time.perf_counter()
                env._setup_plugin_specific_environment(services, TIMESTAMP)
                env_end = time.perf_counter()

                environment_times.append(env_end - env_start)
                record_property(f"{env_name}_setup_time_s", env_end - env_start)
                total_operations += ops["register"] + ops["modify"]

                memory_monitor.update_peak()

        memory_metrics = memory_monitor.stop()

        # Performance analysis
        total_time = timer.duration
        average_env_time = statistics.mean(environment_times)
        record_property("total_time_s", total_time)

        # All environments should complete within reasonable time
        assert (
            total_time < 60.0
        ), f"Combined environment setup too slow: {total_time:.1f}s"
        assert (
            average_env_time < 15.0
        ), f"Average environment time too high: {average_env_time:.1f}s"

        # Memory usage should be manageable even with all environments
        assert (
            memory_metrics["increase_mb"] < 500
        ), f"Memory usage too high: {memory_metrics['increase_mb']:.1f}MB"
        assert (
            memory_metrics["peak_mb"] < 1000
        ), f"Peak memory too high: {memory_metrics['peak_mb']:.1f}MB"

        # Operations should complete successfully
        expected_min_operations = (
            len(environments) * service_count
        )  # At least one operation per env per service
        assert (
            total_operations >= expected_min_operations
        ), f"Not enough operations completed: {total_operations} < {expected_min_operations}"

        print("\nMemory Intensive Combination Stress Test:")
        print(f"  Environments: {len(environments)}")
        print(f"  Services per environment: {service_count}")
        print(f"  Total time: {total_time:.1f}s")
        print(f"  Average environment time: {average_env_time:.1f}s")
        print(f"  Total operations: {total_operations}")
        print(f"  Memory usage: {memory_metrics['increase_mb']:.1f}MB")
        print(f"  Peak memory: {memory_metrics['peak_mb']:.1f}MB")

    @pytest.mark.slow
    def test_repeated_setup_teardown_cycle(self, temp_output_dir, record_property):
        """Stress test with repeated setup/teardown cycles to check for memory leaks."""
        cycles = 50
        services_per_cycle = 20

        memory_snapshots = []
        cycle_times = []

        initial_memory = psutil.Process().memory_info().rss / 1024 / 1024

        for cycle in range(cycles):
            gc.collect()  # Force garbage collection

            # Create fresh services for this cycle
            services = create_mock_services(services_per_cycle)
            event_manager = EventManager()

            # Initialize environment
            env = GperfCpuEnvironment(
                env_config_to_test=GperfCpuConfig(),
                output_dir=temp_output_dir,
                env_type="execution",
                env_sub_type="gperf_cpu",
                event_manager=event_manager,
            )

            # Mock operations
            def mock_register(*args, **kwargs):
                pass

            def mock_modify(*args):
                return {"success": True}

            env.register_output_file = mock_register
            env.modify_service_commands = mock_modify

            cycle_start = time.perf_counter()
            env._setup_plugin_specific_environment(services, f"cycle_{cycle:03d}")
            cycle_end = time.perf_counter()

            cycle_times.append(cycle_end - cycle_start)

            # Clear references to allow garbage collection
            del env
            del services
            del event_manager

            # Monitor memory every 10 cycles
            if cycle % 10 == 0:
                gc.collect()
                current_memory = psutil.Process().memory_info().rss / 1024 / 1024
                memory_snapshots.append(current_memory)

        final_memory = psutil.Process().memory_info().rss / 1024 / 1024

        # Analyze results
        average_cycle_time = statistics.mean(cycle_times)
        memory_increase = final_memory - initial_memory
        record_property("average_cycle_time_s", average_cycle_time)

        # Performance requirements
        assert (
            average_cycle_time < 1.0
        ), f"Cycle time too high: {average_cycle_time:.3f}s"

        # Memory leak detection
        # Allow some memory increase but it shouldn't be excessive
        max_acceptable_increase = 50  # MB
        assert (
            memory_increase < max_acceptable_increase
        ), f"Possible memory leak: {memory_increase:.1f}MB increase over {cycles} cycles"

        # Memory growth should not be strictly increasing (evidence of leaks)
        if len(memory_snapshots) > 2:
            memory_trend = []
            for i in range(1, len(memory_snapshots)):
                memory_trend.append(memory_snapshots[i] - memory_snapshots[i - 1])

            # Most measurements should show little to no growth
            stable_measurements = sum(
                1 for diff in memory_trend if diff < 2.0
            )  # < 2MB growth
            stability_ratio = stable_measurements / len(memory_trend)

            assert (
                stability_ratio > 0.7
            ), f"Memory growth too consistent, possible leak: {stability_ratio:.2f}"

        print("\nRepeated Setup/Teardown Stress Test:")
        print(f"  Cycles: {cycles}")
        print(f"  Services per cycle: {services_per_cycle}")
        print(f"  Average cycle time: {average_cycle_time:.3f}s")
        print(f"  Memory increase: {memory_increase:.1f}MB")
        print(f"  Final memory: {final_memory:.1f}MB")
        print(f"  Memory snapshots: {memory_snapshots}")

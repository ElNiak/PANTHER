"""Fixtures and utilities for output collection tests."""

import shutil
import tempfile
from pathlib import Path

import pytest
import yaml


@pytest.fixture
def test_config_loader():
    """Configuration loader for test configs."""

    def load_config(config_file: str):
        config_path = Path(__file__).parent / config_file
        with open(config_path, "r") as f:
            return yaml.safe_load(f)

    return load_config


@pytest.fixture
def output_validator():
    """Utility for validating output collection results."""

    class OutputValidator:
        @staticmethod
        def validate_standard_outputs(log_dir: Path, service_name: str):
            """Validate standard output files exist."""
            required_files = ["stdout.log", "stderr.log", "sslkeylogfile.txt"]

            for filename in required_files:
                file_path = log_dir / filename
                assert file_path.exists(), f"Missing {filename} for {service_name}"

        @staticmethod
        def validate_pcap_files(log_dir: Path, service_name: str):
            """Validate packet capture files exist."""
            pcap_files = list(log_dir.glob("*.pcap")) + list(log_dir.glob("*.pcapng"))
            assert pcap_files, f"No packet capture files for {service_name}"

        @staticmethod
        def validate_enhanced_patterns(log_dir: Path):
            """Validate enhanced pattern matching."""
            # Check for additional SSL and pcap files
            additional_ssl = [
                f
                for f in log_dir.glob("*")
                if "ssl" in f.name.lower() or "key" in f.name.lower()
            ]
            additional_pcap = [
                f
                for f in log_dir.glob("*")
                if any(ext in f.name for ext in [".cap", "capture", "packet"])
            ]

            return (
                len(additional_ssl) > 1 or len(additional_pcap) > 1
            )  # More than just standard files

    return OutputValidator


@pytest.fixture
def experiment_runner():
    """Utility for running test experiments."""

    class ExperimentRunner:
        def __init__(self, base_dir: Path):
            self.base_dir = base_dir

        def run_experiment(
            self, config_file: Path, output_dir: Path, timeout: int = 300
        ):
            """Run a PANTHER experiment with the given configuration."""
            import subprocess

            cmd = [
                "python",
                "-m",
                "panther",
                "--experiment-config",
                str(config_file),
                "--output-dir",
                str(output_dir),
            ]

            try:
                result = subprocess.run(
                    cmd,
                    cwd=self.base_dir,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )

                return {
                    "success": result.returncode == 0,
                    "returncode": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                }

            except subprocess.TimeoutExpired:
                return {
                    "success": False,
                    "returncode": -1,
                    "stdout": "",
                    "stderr": "Experiment timed out",
                }

    # Get PANTHER root directory
    panther_root = Path(__file__).parent.parent.parent.parent
    return ExperimentRunner(panther_root)


@pytest.fixture
def temp_experiment_dir():
    """Create temporary directory for experiment outputs."""
    temp_dir = tempfile.mkdtemp(prefix="panther_test_experiment_")
    yield Path(temp_dir)
    shutil.rmtree(temp_dir, ignore_errors=True)


@pytest.fixture
def file_monitor():
    """Utility for monitoring file creation and changes."""

    class FileMonitor:
        def __init__(self):
            self.monitored_files = {}

        def add_file(self, file_path: Path):
            """Add a file to monitor."""
            self.monitored_files[str(file_path)] = {
                "exists": file_path.exists(),
                "size": file_path.stat().st_size if file_path.exists() else 0,
                "mtime": file_path.stat().st_mtime if file_path.exists() else 0,
            }

        def check_changes(self):
            """Check for changes in monitored files."""
            changes = {}

            for file_path_str, initial_state in self.monitored_files.items():
                file_path = Path(file_path_str)
                current_state = {
                    "exists": file_path.exists(),
                    "size": file_path.stat().st_size if file_path.exists() else 0,
                    "mtime": file_path.stat().st_mtime if file_path.exists() else 0,
                }

                if current_state != initial_state:
                    changes[file_path_str] = {
                        "initial": initial_state,
                        "current": current_state,
                    }

            return changes

        def wait_for_file(self, file_path: Path, timeout: int = 30):
            """Wait for a file to be created."""
            import time

            start_time = time.time()
            while time.time() - start_time < timeout:
                if file_path.exists():
                    return True
                time.sleep(0.1)
            return False

    return FileMonitor


@pytest.fixture
def cleanup_helper():
    """Helper for cleaning up test resources."""
    cleanup_tasks = []

    class CleanupHelper:
        def add_cleanup(self, cleanup_func, *args, **kwargs):
            """Add a cleanup task to be executed later."""
            cleanup_tasks.append((cleanup_func, args, kwargs))

    helper = CleanupHelper()

    yield helper

    # Execute cleanup tasks
    for cleanup_func, args, kwargs in cleanup_tasks:
        try:
            cleanup_func(*args, **kwargs)
        except Exception as e:
            print(f"Cleanup task failed: {e}")

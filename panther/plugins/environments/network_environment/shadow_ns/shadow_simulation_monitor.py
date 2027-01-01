"""Background monitor of a Shadow NS simulation."""

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict

from ..base_environment_monitor import BaseEnvironmentMonitor, ServiceHealthState
from ..link_safe_copy import RefusedPlaceError, opener_below

if TYPE_CHECKING:
    from panther.config.core.models.environment import EnvironmentConfig

    from .shadow_ns import ShadowNsEnvironment

# The container's states in which no simulation runs any more
ENDED_STATES = ("exited", "dead", "missing")


class ShadowSimulationMonitor(BaseEnvironmentMonitor):
    """Background Shadow simulation monitor for non-blocking deployments.

    The simulation's end is its container's: one that exited 0 ends the test's
    wait and sends no error, and one that exited with another code, or is gone,
    counts a failure, which at the threshold ends the test early. The
    simulator's own ERROR lines raise that count and end nothing by themselves.
    """

    def __init__(self, shadow_env: "ShadowNsEnvironment", config: "EnvironmentConfig"):
        """Initialize the monitor for a Shadow NS environment.

        Args:
            shadow_env: The Shadow NS environment whose simulation is monitored.
            config: The monitoring configuration.
        """
        # Initialize base monitor
        super().__init__(shadow_env, config, shadow_env.logger)

        # Shadow NS specific attributes
        self.shadow_env = shadow_env
        self.expected_duration = shadow_env.simulation_duration

        # Simulation state tracking (specific to Shadow simulation monitoring)
        self.simulation_state = ServiceHealthState.STARTING
        self.simulation_start_time = None

        # Process monitoring (Shadow specific)
        self.shadow_process = None
        self.shadow_output_file = None
        # Bytes of the output file already read, so each line is counted once
        self._output_read = 0
        # Whether a WARNING said that the output file is not read
        self._output_refused = False

    def start_monitoring(self, shadow_process, output_file=None):
        """Start Shadow simulation monitoring with process and output file."""
        # Store Shadow-specific monitoring parameters
        self.shadow_process = shadow_process
        self.shadow_output_file = output_file
        self.simulation_start_time = time.time()

        # Use base class start_monitoring (no args needed)
        super().start_monitoring()

    def _check_health(self):
        """Check health of Shadow simulation and handle failures (Shadow NS specific)."""
        with self.lock:
            # Check if process is still running
            if self.shadow_process and self.shadow_process.poll() is not None:
                # Process has terminated
                exit_code = self.shadow_process.returncode
                self._handle_process_termination(exit_code)
                return

            # The state comes before the log, so that the log of a simulation
            # that ended is read to its end
            state = self.shadow_env.container_state()
            if self.stop_event.is_set():
                # Stopped while Docker answered: the environment reads the end
                return
            ended = state is not None and state[0] in ENDED_STATES
            self._check_simulation_progress(ended)
            if ended:
                self._handle_end(*state)

    def _check_simulation_progress(self, ended=False):
        """Check Shadow simulation progress from output logs.

        The container can put a link in the place of the log or of its folder. The
        log is then not read, and one WARNING names the link.

        Args:
            ended: Whether the simulation ended, so that its last line is
                whole even without a line break.
        """
        if not self.shadow_output_file:
            return
        try:
            # The log is in shadow-results, which is in the run's own folder: the
            # container can replace the first, not the second
            opener = opener_below(Path(self.shadow_output_file).parents[1])
            # Read what was written since the last check; a line still being
            # written waits for the next one
            with open(self.shadow_output_file, "rb", opener=opener) as f:
                f.seek(self._output_read)
                written = f.read()
            whole = written if ended else written[: written.rfind(b"\n") + 1]
            self._output_read += len(whole)

            for line in whole.decode(errors="replace").splitlines():
                # Check for Shadow error patterns
                if "ERROR" in line or "CRITICAL" in line:
                    self.logger.error(f"Shadow error detected: {line.strip()}")
                    self.failure_count += 1

                # Update state based on content
                if (
                    self.simulation_state == ServiceHealthState.STARTING
                    and "starting simulation" in line.lower()
                ):
                    self.simulation_state = ServiceHealthState.RUNNING
                    self.logger.info("Shadow simulation is now running")

        except FileNotFoundError:
            return
        except RefusedPlaceError as e:
            if not self._output_refused:
                self._output_refused = True
                self.logger.warning(
                    f"{e.reason}: it is left alone, and the errors that the "
                    "simulator logs are not reported"
                )
        except Exception as e:
            self.logger.debug(f"Could not read simulation output: {e}")

    def _handle_end(self, status, exit_code):
        """Handle a container that ended or is gone.

        Args:
            status: The container's state, one of ``ENDED_STATES``.
            exit_code: Its exit code, which says nothing of a missing one.
        """
        if status == "missing":
            self.simulation_state = ServiceHealthState.FAILED
            self._handle_failure("The Shadow container is gone")
        else:
            self._handle_process_termination(exit_code)

    def _handle_process_termination(self, exit_code):
        """Handle Shadow process termination using base class logic."""
        if exit_code == 0:
            self.simulation_state = ServiceHealthState.COMPLETED
            self.logger.info("Shadow simulation completed successfully")
            self.shadow_env.end_wait_on_completion("Shadow simulation exited (code 0)")
            self.monitoring_active = False
        else:
            self.simulation_state = ServiceHealthState.FAILED
            self.logger.error(f"Shadow simulation failed with exit code: {exit_code}")
            # Use base class failure handling
            self._handle_failure(f"Shadow process exited with code {exit_code}")

    def _parse_duration(self, duration_str):
        """Parse duration string (e.g., '300s') to seconds."""
        if isinstance(duration_str, (int, float)):
            return float(duration_str)

        if duration_str.endswith("s"):
            return float(duration_str[:-1])
        elif duration_str.endswith("m"):
            return float(duration_str[:-1]) * 60
        elif duration_str.endswith("h"):
            return float(duration_str[:-1]) * 3600
        else:
            # Assume seconds if no unit
            return float(duration_str)

    def _get_monitor_name(self) -> str:
        """Get unique monitor name for Shadow simulation."""
        return f"ShadowSim-{self.shadow_env.env_name}"

    def _should_terminate(self) -> bool:
        """Shadow simulations should terminate on critical failures."""
        return True  # Simulation failures should always terminate

    def _get_termination_details(self) -> Dict[str, Any]:
        """Get Shadow simulation specific termination details."""
        return {
            "monitor_type": "shadow_simulation",
            "simulation_state": self.simulation_state.value,
            "expected_duration": self.expected_duration,
            "simulation_start_time": self.simulation_start_time,
            "shadow_process_id": (
                self.shadow_process.pid if self.shadow_process else None
            ),
            "shadow_output_file": self.shadow_output_file,
            "duration_seconds": self._parse_duration(self.expected_duration),
        }

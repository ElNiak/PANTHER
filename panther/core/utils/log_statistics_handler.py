"""Log Statistics Handler.

Custom logging handler that intercepts log messages and feeds them to the
statistics collector for real-time analysis and reporting.
"""

import logging
import threading
import time
from typing import Optional, Union

from .feature_registry import feature_registry
from .log_statistics_collector import LogStatisticsCollector, detect_feature_from_path


class LogStatisticsHandler(logging.Handler):
    """Custom logging handler for collecting statistics from log messages.

    This handler intercepts all log messages and forwards them to the
    statistics collector while maintaining minimal performance impact.
    """

    def __init__(self, collector: LogStatisticsCollector, level: int = logging.NOTSET):
        """Initialize the statistics handler.

        Args:
            collector: The statistics collector to feed messages to
            level: Minimum logging level to handle
        """
        super().__init__(level)
        self.collector = collector
        self._lock = threading.RLock()
        self._enabled = True
        self._last_flush = time.time()
        self._flush_interval = 5.0  # Flush every 5 seconds

    def emit(self, record: logging.LogRecord) -> None:
        """Process a log record and send it to the statistics collector.

        Args:
            record: The log record to process
        """
        if not self._enabled:
            return

        try:
            with self._lock:
                # Enhance record with additional information
                self._enhance_record(record)

                # Send to collector
                self.collector.record_log_message(record)

                # Periodic flush
                current_time = time.time()
                if current_time - self._last_flush >= self._flush_interval:
                    self.flush()
                    self._last_flush = current_time

        except Exception as e:
            # Avoid infinite recursion if statistics collection fails
            # Don't use logging here as it could cause recursion
            print(f"Error in LogStatisticsHandler.emit: {e}")

    def _enhance_record(self, record: logging.LogRecord) -> None:
        """Enhance the log record with additional metadata.

        Args:
            record: The log record to enhance
        """
        # Detect and add feature information
        if not hasattr(record, "feature"):
            feature = self._detect_feature(record)
            if feature:
                record.feature = feature

        # Add message length for analysis
        if not hasattr(record, "message_length"):
            try:
                record.message_length = len(record.getMessage())
            except Exception:
                record.message_length = 0

    def _detect_feature(self, record: logging.LogRecord) -> Optional[str]:
        """Detect the feature associated with a log record.

        Args:
            record: The log record to analyze

        Returns:
            Detected feature name or None
        """
        # Try various sources for feature detection
        # The module name is asked first, so a fallback-pattern hit on it (http,
        # workflow_tracker) beats a primary hit on the logger name; LoggerFactory asks
        # only the logger name.
        sources = [
            getattr(record, "module", ""),
            record.name,
        ]

        for source in sources:
            if source:
                feature = feature_registry.detect_feature(source)
                if feature:
                    return feature

        return detect_feature_from_path(getattr(record, "pathname", None))

    def flush(self) -> None:
        """Flush any buffered records.

        This method is called periodically to ensure statistics are up-to-date.
        """
        try:
            # Force collector to update any internal buffers or calculations
            if hasattr(self.collector, "flush"):
                self.collector.flush()
        except Exception as e:
            print(f"Error in LogStatisticsHandler.flush: {e}")

    def close(self) -> None:
        """Close the handler and clean up resources."""
        try:
            self._enabled = False
            self.flush()
            super().close()
        except Exception as e:
            print(f"Error in LogStatisticsHandler.close: {e}")

    def enable(self) -> None:
        """Enable statistics collection."""
        with self._lock:
            self._enabled = True

    def disable(self) -> None:
        """Disable statistics collection."""
        with self._lock:
            self._enabled = False


class BufferedLogStatisticsHandler(LogStatisticsHandler):
    """Buffered version of LogStatisticsHandler for high-volume logging.

    This handler buffers log records and processes them in batches
    to reduce overhead in high-throughput scenarios.
    """

    def __init__(
        self,
        collector: LogStatisticsCollector,
        buffer_size: int = 100,
        flush_interval: float = 1.0,
        level: int = logging.NOTSET,
    ):
        """Initialize the buffered statistics handler.

        Args:
            collector: The statistics collector to feed messages to
            buffer_size: Number of records to buffer before processing
            flush_interval: Maximum time between flushes (seconds)
            level: Minimum logging level to handle
        """
        super().__init__(collector, level)
        self._buffer = []
        self._buffer_size = buffer_size
        self._flush_interval = flush_interval
        self._flush_thread = None
        self._stop_flush_thread = threading.Event()

        # Start background flush thread
        self._start_flush_thread()

    def emit(self, record: logging.LogRecord) -> None:
        """Buffer a log record for batch processing.

        Args:
            record: The log record to buffer
        """
        if not self._enabled:
            return

        with self._lock:
            self._enhance_record(record)

            # Add to buffer
            self._buffer.append(record)

            # Flush if buffer is full
            if len(self._buffer) >= self._buffer_size:
                self._flush_buffer()

    def _flush_buffer(self) -> None:
        """Process all buffered records."""
        if not self._buffer:
            return

        try:
            # Process all buffered records
            for record in self._buffer:
                self.collector.record_log_message(record)

            self._buffer.clear()

        except Exception as e:
            print(f"Error in BufferedLogStatisticsHandler._flush_buffer: {e}")
            self._buffer.clear()  # Clear buffer to prevent memory buildup

    def _start_flush_thread(self) -> None:
        """Start background thread for periodic flushing."""

        def flush_worker():
            while not self._stop_flush_thread.wait(self._flush_interval):
                with self._lock:
                    if self._buffer:
                        self._flush_buffer()

        self._flush_thread = threading.Thread(target=flush_worker, daemon=True)
        self._flush_thread.start()

    def flush(self) -> None:
        """Force flush of buffered records."""
        with self._lock:
            self._flush_buffer()
        super().flush()

    def close(self) -> None:
        """Close the handler and clean up resources."""
        # Stop flush thread
        if self._flush_thread and self._flush_thread.is_alive():
            self._stop_flush_thread.set()
            self._flush_thread.join(timeout=2.0)

        # Flush remaining records
        with self._lock:
            self._flush_buffer()

        super().close()


def create_statistics_handler(
    collector: LogStatisticsCollector,
    handler_type: str = "standard",
    **kwargs: Union[int, float],
) -> LogStatisticsHandler:
    """Factory function to create appropriate statistics handler.

    Args:
        collector: The statistics collector instance
        handler_type: Type of handler ('standard' or 'buffered')
        **kwargs: Additional arguments for handler configuration

    Returns:
        Configured LogStatisticsHandler instance
    """
    if handler_type == "buffered":
        return BufferedLogStatisticsHandler(collector, **kwargs)
    else:
        return LogStatisticsHandler(collector, **kwargs)

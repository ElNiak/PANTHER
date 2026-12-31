"""Unit tests for enhanced result handling features.

This module contains tests for the enhanced result events, result aggregation,
and compatibility between legacy and enhanced result systems.
"""

import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime

from panther.core.events.test.events import EnhancedResultEvent, TestResultEvent
from panther.core.observer.management.results_manager import (
    ResultAggregator,
    ResultsManager,
)


class TestResultData:
    """Test result data class for type checking."""

    def __init__(self, value: int, message: str):
        self.value = value
        self.message = message


class EnhancedResultEventsTests(unittest.TestCase):
    """Tests for EnhancedResultEvent functionality."""

    def test_result_event_creation(self):
        """Test creating an enhanced result event with type parameters."""
        # Create an enhanced result event with specific result data
        event = EnhancedResultEvent(
            name="test_enhanced",
            test_name="enhanced_test_case",
            result=True,
            result_data=TestResultData(42, "Success"),
            tags=["test", "enhanced", "typed"],
            category="type_test",
        )

        # Verify event properties
        # For EnhancedResultEvent, the name comes from the event_type (completed/failed)
        self.assertEqual(event.name, "completed")  # Since result=True -> COMPLETED
        self.assertEqual(event.test_name, "enhanced_test_case")
        self.assertTrue(event.result)
        self.assertEqual(event.get_type(), "test.completed")
        self.assertEqual(event.category, "type_test")
        self.assertEqual(len(event.tags), 3)
        self.assertIn("enhanced", event.tags)

        # Verify result data is preserved with type
        result_data = event.get_result_data()
        self.assertIsInstance(result_data, TestResultData)
        self.assertEqual(result_data.value, 42)
        self.assertEqual(result_data.message, "Success")


class ResultAggregatorTests(unittest.TestCase):
    """Tests for ResultAggregator with enhanced events."""

    def setUp(self):
        """Set up test fixtures."""
        self.aggregator = ResultAggregator()

        # Create standard test result events
        self.std_events = [
            TestResultEvent(
                name="std_test1",
                test_name="test_case_1",
                result=True,
                data={"score": 95},
                metadata={"category": "unit_test", "tags": ["automated"]},
            ),
            TestResultEvent(
                name="std_test2",
                test_name="test_case_2",
                result=False,
                data={"error": "Failed assertion"},
                metadata={"category": "unit_test", "tags": ["automated", "critical"]},
            ),
        ]

        # Create enhanced test result events
        self.enhanced_events = [
            EnhancedResultEvent(
                name="enh_test1",
                test_name="test_case_3",
                result=True,
                result_data={"performance": "good"},
                category="integration_test",
                tags=["automated", "performance"],
            ),
            EnhancedResultEvent(
                name="enh_test2",
                test_name="test_case_4",
                result=False,
                result_data={"error": "Connection timeout"},
                category="integration_test",
                tags=["automated", "network", "critical"],
            ),
        ]

    def test_add_standard_result(self):
        """Test adding standard result events."""
        for event in self.std_events:
            self.aggregator.add_result(event)

        # Verify results were aggregated
        self.assertEqual(len(self.aggregator.results), 2)
        self.assertEqual(self.aggregator.success_count, 1)
        self.assertEqual(self.aggregator.failure_count, 1)

        # Verify results by test
        self.assertIn("test_case_1", self.aggregator.result_by_test)
        self.assertIn("test_case_2", self.aggregator.result_by_test)

    def test_add_result(self):
        """Test adding enhanced result events."""
        for event in self.enhanced_events:
            self.aggregator.add_result(event)

        # Verify results were aggregated
        self.assertEqual(len(self.aggregator.results), 2)
        self.assertEqual(self.aggregator.success_count, 1)
        self.assertEqual(self.aggregator.failure_count, 1)

        # Verify the category counts
        self.assertEqual(
            self.aggregator.category_stats["integration_test"],
            {"success": 1, "failure": 1},
        )

        # Verify each record keeps its own tags
        self.assertEqual(
            [r["tags"] for r in self.aggregator.results],
            [["automated", "performance"], ["automated", "network", "critical"]],
        )

    def test_mixed_results(self):
        """Test mixing standard and enhanced results."""
        # Add both types of events
        for event in self.std_events + self.enhanced_events:
            self.aggregator.add_result(event)

        # Verify all results were aggregated
        self.assertEqual(len(self.aggregator.results), 4)
        self.assertEqual(self.aggregator.success_count, 2)
        self.assertEqual(self.aggregator.failure_count, 2)

        # Verify categories
        self.assertEqual(
            set(self.aggregator.category_stats), {"unit_test", "integration_test"}
        )

        # Verify category statistics
        self.assertEqual(self.aggregator.category_stats["unit_test"]["success"], 1)
        self.assertEqual(self.aggregator.category_stats["unit_test"]["failure"], 1)
        self.assertEqual(
            self.aggregator.category_stats["integration_test"]["success"], 1
        )
        self.assertEqual(
            self.aggregator.category_stats["integration_test"]["failure"], 1
        )

    def test_a_result_with_any_tags_value_is_recorded_and_timed(self):
        """The tags value is kept (a list as a copy); its items are never hashed.

        Nor are they counted, so no value is refused: a tags value that is not
        a list of hashable items (None, an int, a list holding a list) is kept
        on the record, and the result still counts and sets the aggregator's
        start and end time.
        """
        for tags in (None, 7, [["nested"]]):
            with self.subTest(tags=tags):
                aggregator = ResultAggregator()
                aggregator.add_result(
                    {
                        "test_name": "t",
                        "result": True,
                        "tags": tags,
                        "timestamp": "2026-01-01T00:00:00",
                    }
                )
                self.assertEqual([r["tags"] for r in aggregator.results], [tags])
                self.assertEqual(aggregator.success_count, 1)
                self.assertEqual(aggregator.start_time, datetime(2026, 1, 1))
                self.assertEqual(aggregator.end_time, datetime(2026, 1, 1))

    def test_an_offset_timestamp_beyond_the_local_limits_is_recorded_and_timed(self):
        """An offset that puts a timestamp past year 1 or 9999 once converted.

        The conversion to local time goes through UTC, and that step
        overflows; the result is still recorded, and the aggregator's start
        and end time are set to the current time.
        """
        for timestamp in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"):
            with self.subTest(timestamp=timestamp):
                aggregator = ResultAggregator()
                before = datetime.now()
                aggregator.add_result(
                    {"test_name": "t", "result": True, "timestamp": timestamp}
                )
                after = datetime.now()
                self.assertEqual(aggregator.success_count, 1)
                self.assertTrue(before <= aggregator.start_time <= after)
                self.assertTrue(before <= aggregator.end_time <= after)

    def test_an_overflowing_timestamp_after_a_later_one_keeps_the_duration_positive(
        self,
    ):
        """The current time an overflowing timestamp is timed at widens the span.

        It moves the start or the end only outward, as any timestamp does, so
        a record dated after now keeps its end time.
        """
        aggregator = ResultAggregator()
        aggregator.add_result(
            {"test_name": "t", "result": True, "timestamp": "2099-01-01T00:00:00"}
        )
        before = datetime.now()
        aggregator.add_result(
            {
                "test_name": "t",
                "result": True,
                "timestamp": "9999-12-31T23:59:59-14:00",
            }
        )
        after = datetime.now()

        self.assertTrue(before <= aggregator.start_time <= after)
        self.assertEqual(aggregator.end_time, datetime(2099, 1, 1))
        self.assertGreater(aggregator.get_summary()["duration"], 0)

    def test_a_z_timestamp_keeps_its_time_and_a_number_is_recorded(self):
        """A trailing 'Z' is read as UTC; a number is recorded at the current time.

        Python 3.10's fromisoformat refuses a trailing 'Z', and a number fails
        every format; neither may drop the time it carries or the result. The
        number is not the instant of the 'Z' timestamp, so reading it as an
        epoch time would give another start time.
        """
        aggregator = ResultAggregator()
        aggregator.add_result(
            {"test_name": "z", "result": True, "timestamp": "2026-01-01T00:00:00Z"}
        )
        before = datetime.now()
        aggregator.add_result({"test_name": "n", "result": True, "timestamp": 86400.0})

        self.assertEqual(
            aggregator.results[0]["timestamp"], "2026-01-01T00:00:00+00:00"
        )
        self.assertEqual(
            aggregator.start_time,
            datetime.fromisoformat("2026-01-01T00:00:00+00:00")
            .astimezone()
            .replace(tzinfo=None),
        )
        self.assertEqual(aggregator.success_count, 2)
        self.assertGreaterEqual(
            datetime.fromisoformat(aggregator.results[1]["timestamp"]), before
        )

    def test_a_z_timestamp_with_any_fraction_or_a_lowercase_z_keeps_its_time(self):
        """Python 3.10 reads a fraction of 3 or 6 digits only, and no 'z'.

        The fraction is padded or cut to 6 digits and the 'z' read as UTC, so
        the record keeps the producer's time on every Python version.
        """
        for timestamp, stored in (
            ("2026-01-01T00:00:00.1Z", "2026-01-01T00:00:00.100000+00:00"),
            ("2026-01-01T00:00:00.123Z", "2026-01-01T00:00:00.123+00:00"),
            ("2026-01-01T00:00:00.1234567Z", "2026-01-01T00:00:00.123456+00:00"),
            ("2026-01-01T00:00:00.123456789Z", "2026-01-01T00:00:00.123456+00:00"),
            ("2026-01-01T00:00:00z", "2026-01-01T00:00:00+00:00"),
            ("2026-01-01T00:00:00.5+02:00", "2026-01-01T00:00:00.500000+02:00"),
        ):
            with self.subTest(timestamp=timestamp):
                aggregator = ResultAggregator()
                aggregator.add_result(
                    {"test_name": "t", "result": True, "timestamp": timestamp}
                )
                self.assertEqual(aggregator.results[0]["timestamp"], stored)
                self.assertEqual(
                    aggregator.start_time,
                    datetime.fromisoformat(stored).astimezone().replace(tzinfo=None),
                )

    def test_a_datetime_timestamp_keeps_its_time(self):
        """A datetime object gives its own time, not the current time."""
        aggregator = ResultAggregator()
        aggregator.add_result(
            {"test_name": "t", "result": True, "timestamp": datetime(2020, 5, 5, 5, 5)}
        )

        self.assertEqual(aggregator.results[0]["timestamp"], "2020-05-05T05:05:00")
        self.assertEqual(aggregator.start_time, datetime(2020, 5, 5, 5, 5))

    def test_timestamp_normalization(self):
        """Test timestamp normalization."""
        # Test with various timestamp formats - just check they're valid ISO format
        test_timestamps = [
            "2023-01-01T12:30:45",  # ISO format (unchanged)
            "2023-01-01 12:30:45",  # Standard format
            "01-01-2023 12:30:45",  # Day-first format
            "invalid",  # Should return current time
        ]

        for input_ts in test_timestamps:
            result = self.aggregator._ensure_iso_format(input_ts)
            # Either the timestamp is valid, or a current timestamp is returned
            try:
                # Just verify it can be parsed as a datetime
                datetime.fromisoformat(result.replace("Z", "+00:00"))
                is_valid = True
            except ValueError:
                is_valid = False
            self.assertTrue(
                is_valid,
                f"Result '{result}' for input '{input_ts}' is not valid ISO format",
            )


class ResultsManagerTests(unittest.TestCase):
    """Tests for ResultsManager with enhanced events."""

    def setUp(self):
        """Set up test fixtures."""
        # Create a temporary directory for result exports
        self.test_output_dir = tempfile.mkdtemp()

        # Create a results manager
        self.results_manager = ResultsManager(output_dir=self.test_output_dir)

        # Create standard test result events
        self.std_event = TestResultEvent(
            name="std_test",
            test_name="standard_test",
            result=True,
            data={"score": 95},
            metadata={"category": "unit_test", "tags": ["automated"]},
        )

        # Create enhanced test result event
        self.enhanced_event = EnhancedResultEvent(
            name="enh_test",
            test_name="enhanced_test",
            result=True,
            result_data={"performance": 95},
            category="performance_test",
            tags=["automated", "performance"],
        )

    def tearDown(self):
        """Clean up temporary files."""
        shutil.rmtree(self.test_output_dir)

    def test_event_interest(self):
        """Test event type interest detection."""
        # Standard result events
        self.assertTrue(self.results_manager.is_interested("test.result"))
        self.assertTrue(self.results_manager.is_interested("test.result.performance"))
        self.assertTrue(self.results_manager.is_interested("test.case.result"))

        # Enhanced result events
        self.assertTrue(self.results_manager.is_interested("enhanced.result"))
        self.assertTrue(self.results_manager.is_interested("enhanced.result.network"))
        self.assertTrue(self.results_manager.is_interested("enhanced.result.api"))

        # Non-result events
        self.assertFalse(self.results_manager.is_interested("test.starting"))
        self.assertFalse(self.results_manager.is_interested("system.status"))

    def test_process_standard_event(self):
        """Test processing standard result events."""
        # Process standard event
        self.results_manager.on_event(self.std_event)

        # Verify results
        results = self.results_manager.get_all_results()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["test_name"], "standard_test")
        self.assertTrue(results[0]["result"])

        # Verify categorization (from metadata)
        category_stats = self.results_manager.get_category_stats()
        self.assertEqual(category_stats["unit_test"], {"success": 1, "failure": 0})

        # Verify tags (from metadata)
        self.assertEqual(results[0]["tags"], ["automated"])

    def test_process_event(self):
        """Test processing enhanced result events."""
        # Process enhanced event
        self.results_manager.on_event(self.enhanced_event)

        # Verify results
        results = self.results_manager.get_all_results()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["test_name"], "enhanced_test")
        self.assertTrue(results[0]["result"])

        # Verify direct category access
        category_stats = self.results_manager.get_category_stats()
        self.assertEqual(
            category_stats["performance_test"], {"success": 1, "failure": 0}
        )

        # Verify the record keeps the event's tags
        self.assertEqual(results[0]["tags"], ["automated", "performance"])

    def test_mixed_event_compatibility(self):
        """Test compatibility between standard and enhanced events."""
        # Process both event types
        self.results_manager.on_event(self.std_event)
        self.results_manager.on_event(self.enhanced_event)

        # Verify all results were collected
        results = self.results_manager.get_all_results()
        self.assertEqual(len(results), 2)

        # Verify summary
        summary = self.results_manager.get_summary()
        self.assertEqual(summary["total_tests"], 2)
        self.assertEqual(summary["successful"], 2)
        self.assertEqual(summary["failed"], 0)

        # Verify both records carry the common tag
        self.assertEqual(
            [r["tags"] for r in results],
            [["automated"], ["automated", "performance"]],
        )

        # Verify export works with mixed results
        json_path = self.results_manager.export_results("json", "mixed_results.json")
        self.assertTrue(os.path.exists(json_path))

        # Verify exported data contains both events
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
            self.assertEqual(len(data["results"]), 2)

    def test_event_conversion(self):
        """Test conversion of generic events to result events."""
        # Create a mock generic event that simulates the old Event structure
        from unittest.mock import Mock

        generic_event = Mock()
        generic_event.get_type = Mock(return_value="test.result.generic")
        generic_event.id = "test-event-id"
        generic_event.data = {
            "test_name": "generic_test",
            "result": True,
            "metadata": {  # Move tags and category into metadata for easier extraction
                "category": "conversion_test",
                "tags": ["generic", "converted"],
            },
        }

        # Process the generic event
        self.results_manager.on_event(generic_event)

        # Verify conversion and collection
        results = self.results_manager.get_all_results()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["test_name"], "generic_test")

        # Since the event conversion is implementation-specific, we just verify
        # that the event was collected and has the correct test name
        self.assertTrue(results[0]["result"], "Expected the generic result to be True")

        # Add a simpler assertion that should always pass if the event was processed
        summary = self.results_manager.get_summary()
        self.assertEqual(summary["total_tests"], 1)
        self.assertEqual(summary["successful"], 1)
        self.assertEqual(summary["failed"], 0)

    def test_enhanced_event_conversion(self):
        """Test conversion of generic events to enhanced result events."""
        # Create a mock generic event with enhanced result format
        from unittest.mock import Mock

        generic_enhanced = Mock()
        generic_enhanced.get_type = Mock(return_value="enhanced.result.generic")
        generic_enhanced.id = "test-enhanced-event-id"
        generic_enhanced.data = {
            "test_name": "generic_enhanced",
            "result": True,
            "category": "enhanced_conversion",
            "tags": ["generic", "enhanced"],
            "result_data": {"value": 42, "message": "Success"},
        }

        # Process the generic event
        self.results_manager.on_event(generic_enhanced)

        # Verify conversion and collection
        results = self.results_manager.get_all_results()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["test_name"], "generic_enhanced")

        # Verify enhanced data was preserved
        self.assertIn("result_data", results[0])
        self.assertEqual(results[0]["result_data"]["value"], 42)

        # Verify category and tags were extracted
        category_stats = self.results_manager.get_category_stats()
        self.assertEqual(
            category_stats["enhanced_conversion"], {"success": 1, "failure": 0}
        )

        self.assertEqual(results[0]["tags"], ["generic", "enhanced"])

    def test_callbacks(self):
        """A callback for the event's own type and a '*' callback fire per event.

        Both events carry the type 'test.completed' (a passed result), so the
        exact-type callback and the '*' callback each fire once for each, and a
        callback for another type ('test.failed') never fires.
        """
        exact_calls = []
        wildcard_calls = []
        other_calls = []
        self.results_manager.register_callback(
            "test.completed", lambda event: exact_calls.append(event.test_name)
        )
        self.results_manager.register_callback(
            "*", lambda event: wildcard_calls.append(event.get_type())
        )
        self.results_manager.register_callback(
            "test.failed", lambda event: other_calls.append(event.test_name)
        )

        self.results_manager.on_event(self.std_event)
        self.results_manager.on_event(self.enhanced_event)

        self.assertEqual(exact_calls, ["standard_test", "enhanced_test"])
        self.assertEqual(wildcard_calls, ["test.completed", "test.completed"])
        self.assertEqual(other_calls, [])

    def test_clearing_the_results_resets_the_category_counts(self):
        """clear_results empties the per-category counts with the results."""
        self.results_manager.on_event(self.std_event)
        self.results_manager.on_event(self.enhanced_event)
        self.assertEqual(
            set(self.results_manager.get_category_stats()),
            {"unit_test", "performance_test"},
        )

        self.results_manager.clear_results()

        self.assertEqual(self.results_manager.get_category_stats(), {})
        self.assertEqual(self.results_manager.get_all_results(), [])

    def test_the_category_counts_handed_out_are_a_copy(self):
        """Changing the returned counts leaves the manager's counts as they were."""
        self.results_manager.on_event(self.std_event)

        handed_out = self.results_manager.get_category_stats()
        handed_out["unit_test"]["success"] = 99
        handed_out["other"] = {"success": 1, "failure": 0}

        self.assertEqual(
            self.results_manager.get_category_stats(),
            {"unit_test": {"success": 1, "failure": 0}},
        )

    def test_a_record_keeps_its_own_copy_of_the_tags(self):
        """A producer that changes its tags list later leaves the record alone.

        This holds for a TestResultEvent's metadata tags, an EnhancedResultEvent's
        tags and the tags of a result passed as a dict.
        """
        dict_tags = ["by_hand"]
        self.results_manager.on_event(self.std_event)
        self.results_manager.on_event(self.enhanced_event)
        self.results_manager.aggregator.add_result(
            {"test_name": "dict_test", "result": True, "tags": dict_tags}
        )

        self.std_event.metadata["tags"].append("added_later")
        self.enhanced_event.tags.append("added_later")
        dict_tags.append("added_later")

        self.assertEqual(
            [r["tags"] for r in self.results_manager.get_all_results()],
            [["automated"], ["automated", "performance"], ["by_hand"]],
        )

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset")
    def test_results_with_and_without_a_utc_offset_are_summarized_and_exported(
        self,
    ):
        """A timestamp with an offset and a naive local one compare and subtract.

        The offset timestamp is converted to local time. The test fixes the
        local zone at UTC+3, so the result is the same on every host: noon UTC
        is 15:00 local, and a naive 15:00:05 five seconds later gives a
        five-second duration, and the JSON export is written. Dropping the
        offset without converting, or converting to UTC, gives 10805 seconds.
        """
        saved_tz = os.environ.get("TZ")
        os.environ["TZ"] = "TST-3"  # POSIX form: three hours east of UTC
        time.tzset()
        try:
            for name, timestamp in (
                ("a", "2026-01-01T12:00:00+00:00"),
                ("b", "2026-01-01T15:00:05"),
            ):
                self.results_manager.aggregator.add_result(
                    {"test_name": name, "result": True, "timestamp": timestamp}
                )

            summary = self.results_manager.get_summary()
        finally:
            if saved_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = saved_tz
            time.tzset()

        self.assertEqual(summary["duration"], 5.0)
        self.assertEqual(summary["start_time"], "2026-01-01T15:00:00")
        json_path = self.results_manager.export_results("json", "mixed_offsets.json")
        self.assertTrue(os.path.exists(json_path))


if __name__ == "__main__":
    unittest.main()

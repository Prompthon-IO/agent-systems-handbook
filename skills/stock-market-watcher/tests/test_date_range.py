import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

from scripts import stock_watcher as watcher


class DateRangeTests(unittest.TestCase):
    def test_parse_date_accepts_iso_date(self):
        self.assertEqual(watcher.parse_date("2024-02-29"), date(2024, 2, 29))

    def test_parse_date_rejects_non_iso_or_invalid_date(self):
        for value in ("02/29/2024", "2024-02-30", "2024"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    watcher.parse_date(value)

    def test_subtract_months_handles_month_boundaries(self):
        self.assertEqual(
            watcher.subtract_months(date(2024, 3, 31), 1),
            date(2024, 2, 29),
        )
        self.assertEqual(
            watcher.subtract_months(date(2024, 1, 31), 1),
            date(2023, 12, 31),
        )

    def test_subtract_months_handles_year_boundaries(self):
        self.assertEqual(
            watcher.subtract_months(date(2024, 1, 15), 12),
            date(2023, 1, 15),
        )

    def test_subtract_months_rejects_zero_or_negative_months(self):
        for months in (0, -1):
            with self.subTest(months=months):
                with self.assertRaises(ValueError):
                    watcher.subtract_months(date(2024, 1, 31), months)

    def test_get_date_range_uses_end_date_inclusive(self):
        start, end = watcher.get_date_range(3, date(2024, 5, 31))
        self.assertEqual(start, date(2024, 2, 29))
        self.assertEqual(end, date(2024, 5, 31))

    def test_get_date_range_rejects_future_end_date(self):
        today = datetime.now(timezone.utc).date()
        future = today.replace(year=today.year + 1)
        with self.assertRaisesRegex(ValueError, "future"):
            watcher.get_date_range(1, future)

    def test_get_date_range_rejects_non_positive_month_count(self):
        for months in (0, -2):
            with self.subTest(months=months):
                with self.assertRaises(ValueError):
                    watcher.get_date_range(months, date(2024, 5, 31))


if __name__ == "__main__":
    unittest.main()

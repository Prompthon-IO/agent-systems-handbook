"""Test that stock splits trigger rebaseline without false alerts."""
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import sqlite3

from scripts import stock_watcher as watcher


class SplitRebaselineTests(unittest.TestCase):
    """Verify that splits trigger rebaseline and that expired splits allow new comparisons."""

    def test_chart_uses_exchange_dates_for_prices_and_splits(self):
        """An exchange session may start on the preceding UTC date."""
        from urllib.parse import parse_qs, urlparse

        stamps = [
            int(datetime(2024, 1, day, 23, tzinfo=timezone.utc).timestamp())
            for day in (9, 10, 11, 12)
        ]
        response = {"chart": {"result": [{
            "meta": {"currency": "AUD", "exchangeTimezoneName": "Australia/Sydney"},
            "timestamp": stamps,
            "indicators": {"quote": [{"close": [120.0, 120.0, 60.0, 60.0]}]},
            "events": {"splits": {
                str(stamps[0]): {"date": stamps[0]},
                str(stamps[2]): {"date": stamps[2]},
            }},
        }]}}
        with patch.object(watcher, "fetch_json", return_value=response) as fetch:
            quote = watcher.fetch_stock_history(
                "Example", date(2024, 1, 11), date(2024, 1, 12),
                resolved={"ticker": "EXAMPLE.AX"},
            )

        first, last = quote["observations"]
        self.assertEqual(first["exchange_session_date"], "2024-01-11")
        self.assertEqual(last["exchange_session_date"], "2024-01-12")
        self.assertEqual(quote["split_dates"], ["2024-01-12"])
        self.assertFalse(watcher.comparison_is_valid(quote, first, last))
        period1 = parse_qs(urlparse(fetch.call_args.args[0]).query)["period1"][0]
        self.assertLessEqual(int(period1), stamps[1])

    def _create_quote_with_split(
        self, session_date: str, price: float, split_dates: list[str] = None
    ) -> dict:
        """Create a quote with optional split dates."""
        if split_dates is None:
            split_dates = []
        timestamp = int(datetime(2024, 1, 3, 17, tzinfo=timezone.utc).timestamp())
        return {
            "ticker": "AAPL",
            "company": "Apple Inc.",
            "currency": "USD",
            "price_hint": 2,
            "price_basis": "unadjusted",
            "split_dates": split_dates,
            "source_name": "yahoo finance",
            "source_url": "https://query1.finance.yahoo.com",
            "observations": [
                {
                    "exchange_session_date": session_date,
                    "observed_at": f"{session_date}T20:00:00+00:00",
                    "price": price,
                    "price_basis": "unadjusted",
                }
            ],
        }

    def test_split_inside_lookback_skips_comparison_and_rebaselines(self):
        """When a split date falls within the comparison window, baseline is updated silently."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL with an initial baseline
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?, 1)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 150.0, "2024-01-10"),
                )

            # Quote with split date between baseline and new observation
            quote = self._create_quote_with_split(
                session_date="2024-01-15", price=75.0, split_dates=["2024-01-12"]
            )

            # Mock fetch_stock_history to return our quote
            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            # Should rebaseline without alert
            self.assertFalse(result["flag"])
            self.assertEqual(result["reason"], "baseline reestablished after stock split")
            self.assertEqual(result["new_price"], 75.0)
            self.assertEqual(result["new_session_date"], "2024-01-15")

            # Verify baseline was updated in database
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection:
                updated = connection.execute(
                    "SELECT baseline_price, baseline_session_date FROM watched_symbols WHERE company_id = 1"
                ).fetchone()
            self.assertEqual(updated, (75.0, "2024-01-15"))

    def test_split_outside_lookback_allows_comparison(self):
        """When a split date falls outside the 31-day lookback, it should not block comparison."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL with an old baseline (more than 31 days ago)
            old_baseline_date = (date(2024, 1, 15) - timedelta(days=35)).isoformat()
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?, 1)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 150.0, old_baseline_date),
                )

            # Quote with old split date (outside lookback) and significant price change
            # 160/150 = 6.67% change, above 2% threshold
            quote = self._create_quote_with_split(
                session_date="2024-01-15", price=160.0, split_dates=[old_baseline_date]
            )
            quote["observations"].insert(
                0,
                {
                    "exchange_session_date": old_baseline_date,
                    "observed_at": f"{old_baseline_date}T20:00:00+00:00",
                    "price": 150.0,
                    "price_basis": "unadjusted",
                },
            )

            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            # Should allow comparison and trigger alert
            self.assertTrue(result["flag"])
            self.assertAlmostEqual(result["percent_change"], 6.67, places=1)

    def test_post_split_quote_rebaselines_then_enables_next_comparison(self):
        """After a split rebase, the next session should check for significant moves."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL with initial baseline
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?, 1)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 150.0, "2024-01-10"),
                )

            # First: quote with split date that spans baseline → rebaseline
            quote1 = self._create_quote_with_split(
                session_date="2024-01-15", price=75.0, split_dates=["2024-01-12"]
            )
            with patch.object(watcher, "fetch_stock_history", return_value=quote1):
                result1 = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )
            self.assertFalse(result1["flag"])
            self.assertEqual(result1["new_session_date"], "2024-01-15")

            # Verify baseline was updated
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection:
                updated_baseline = connection.execute(
                    "SELECT baseline_price, baseline_session_date FROM watched_symbols WHERE company_id = 1"
                ).fetchone()
            self.assertEqual(updated_baseline, (75.0, "2024-01-15"))

            # Second: new quote with significant change (no split) → should alert
            # 82.5/75.0 = 10% change, above 2% threshold
            quote2 = self._create_quote_with_split(
                session_date="2024-01-16", price=82.5, split_dates=[]
            )
            quote2["observations"].insert(
                0,
                {
                    "exchange_session_date": "2024-01-15",
                    "observed_at": "2024-01-15T20:00:00+00:00",
                    "price": 75.0,
                    "price_basis": "unadjusted",
                },
            )
            with patch.object(watcher, "fetch_stock_history", return_value=quote2):
                result2 = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            # Should trigger alert on the new baseline
            self.assertTrue(result2["flag"])
            self.assertAlmostEqual(result2["percent_change"], 10.0, places=1)

    def test_split_2for1_inside_then_outside_lookback(self):
        """Test 2-for-1 split inside lookback (rebaseline), then outside (allow comparison)."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL with baseline
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?, 1)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 200.0, "2024-01-10"),
                )

            # Phase 1: 2-for-1 split inside lookback
            split_date = "2024-01-12"
            quote1 = self._create_quote_with_split(
                session_date="2024-01-15", price=100.0, split_dates=[split_date]
            )
            with patch.object(watcher, "fetch_stock_history", return_value=quote1):
                result1 = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )
            self.assertFalse(result1["flag"])

            # Phase 2: 35+ days later, same split date is outside lookback
            # Baseline is now 100.0 from 2024-01-15
            future_date = "2024-02-20"  # ~36 days after split
            quote2 = self._create_quote_with_split(
                session_date=future_date, price=110.0, split_dates=[split_date]
            )
            quote2["observations"].insert(
                0,
                {
                    "exchange_session_date": "2024-01-15",
                    "observed_at": "2024-01-15T20:00:00+00:00",
                    "price": 100.0,
                    "price_basis": "unadjusted",
                },
            )
            with patch.object(watcher, "fetch_stock_history", return_value=quote2):
                result2 = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            # Should allow comparison (10% change, above 2% threshold)
            self.assertTrue(result2["flag"])
            self.assertAlmostEqual(result2["percent_change"], 10.0, places=1)

    def test_extended_fetch_covers_gap_with_split(self):
        """When baseline is old (>31 days) and split occurs in gap, extended fetch detects it."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL with baseline 40 days ago
            baseline_date = (date(2024, 1, 15) - timedelta(days=40)).isoformat()
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?, 1)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 100.0, baseline_date),
                )

            # Create a quote that spans from baseline to today
            # Include a split that occurred 35 days after baseline (would be outside 31-day window)
            split_date = (date.fromisoformat(baseline_date) + timedelta(days=35)).isoformat()
            today = date.today().isoformat()
            quote = {
                "ticker": "AAPL",
                "company": "Apple Inc.",
                "currency": "USD",
                "price_hint": 2,
                "price_basis": "unadjusted",
                "split_dates": [split_date],
                "source_name": "yahoo finance",
                "source_url": "https://query1.finance.yahoo.com",
                "observations": [
                    {
                        "exchange_session_date": baseline_date,
                        "observed_at": f"{baseline_date}T20:00:00+00:00",
                        "price": 100.0,
                        "price_basis": "unadjusted",
                    },
                    {
                        "exchange_session_date": today,
                        "observed_at": f"{today}T20:00:00+00:00",
                        "price": 50.0,
                        "price_basis": "unadjusted",
                    },
                ],
            }

            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            # Should rebaseline due to detected split, NOT trigger false alert
            self.assertFalse(result["flag"])
            self.assertEqual(result["reason"], "baseline reestablished after stock split")
            self.assertEqual(result["new_price"], 50.0)

    def test_coverage_error_when_full_interval_unavailable(self):
        """When full baseline-to-latest interval cannot be verified, skip comparison."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL with baseline 40 days ago
            baseline_date = (date.today() - timedelta(days=40)).isoformat()
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?, 1)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 100.0, baseline_date),
                )

            # Create a quote with a gap in coverage
            # Observations start at today-30 (gap of 10 days from baseline)
            # No split dates provided (so we can't verify if one occurred in the gap)
            today = date.today()
            fetch_start = today - timedelta(days=30)
            quote = {
                "ticker": "AAPL",
                "company": "Apple Inc.",
                "currency": "USD",
                "price_hint": 2,
                "price_basis": "unadjusted",
                "split_dates": [],  # No split data
                "source_name": "yahoo finance",
                "source_url": "https://query1.finance.yahoo.com",
                "observations": [
                    {
                        "exchange_session_date": fetch_start.isoformat(),
                        "observed_at": f"{fetch_start.isoformat()}T20:00:00+00:00",
                        "price": 50.0,
                        "price_basis": "unadjusted",
                    },
                    {
                        "exchange_session_date": today.isoformat(),
                        "observed_at": f"{today.isoformat()}T20:00:00+00:00",
                        "price": 55.0,  # 10% change, would trigger alert if compared
                        "price_basis": "unadjusted",
                    },
                ],
            }

            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            # Should NOT trigger alert; should indicate coverage error instead
            self.assertFalse(result["flag"])
            self.assertTrue(result.get("coverage_error", False))
            self.assertIn("Cannot verify stock split history", result.get("reason", ""))

    def test_short_stale_partial_coverage_is_coverage_error(self):
        """A stale partial response must not turn a missing baseline interval into a move."""
        with tempfile.TemporaryDirectory() as directory:
            database_path = watcher.initialize_project(Path(directory), fixture_mode=False)
            baseline_date = "2024-09-03"

            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?, 1)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 100.0, baseline_date),
                )

            quote = {
                "ticker": "AAPL",
                "company": "Apple Inc.",
                "currency": "USD",
                "price_hint": 2,
                "price_basis": "unadjusted",
                "split_dates": [],
                "corporate_actions_verified": True,
                "source_name": "yahoo finance",
                "source_url": "https://query1.finance.yahoo.com",
                "observations": [
                    {
                        "exchange_session_date": "2024-09-16",
                        "observed_at": "2024-09-16T20:00:00+00:00",
                        "price": 50.0,
                        "price_basis": "unadjusted",
                    },
                    {
                        "exchange_session_date": "2024-09-20",
                        "observed_at": "2024-09-20T20:00:00+00:00",
                        "price": 55.0,
                        "price_basis": "unadjusted",
                    },
                ],
            }

            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            self.assertFalse(result["flag"])
            self.assertTrue(result["coverage_error"])
            self.assertIsNone(result["net_change"])
            self.assertIsNone(result["percent_change"])

            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection:
                baseline = connection.execute(
                    """
                    SELECT baseline_price, baseline_session_date
                    FROM watched_symbols
                    WHERE company_id = (SELECT company_id FROM companies WHERE ticker = ?)
                    """,
                    ("AAPL",),
                ).fetchone()
            self.assertEqual(baseline, (100.0, baseline_date))

    def test_split_outside_31_day_fetch_with_no_cached_record_rebaselines(self):
        """An uncached split discovered across the full interval must not alert."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            baseline_date = (date.today() - timedelta(days=40)).isoformat()
            split_date = (date.today() - timedelta(days=35)).isoformat()
            captured_at = datetime.now(timezone.utc).isoformat()

            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", captured_at),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (
                        company_id, added_at, active, baseline_price, baseline_session_date
                    )
                    VALUES (
                        (SELECT company_id FROM companies WHERE ticker = ?),
                        ?, 1, ?, ?
                    )
                    """,
                    ("AAPL", captured_at, 200.0, baseline_date),
                )
                cached_splits = connection.execute(
                    "SELECT COUNT(*) FROM splits s JOIN companies c ON c.company_id = s.company_id "
                    "WHERE c.ticker = ?",
                    ("AAPL",),
                ).fetchone()[0]
            self.assertEqual(cached_splits, 0)

            quote = self._create_quote_with_split(
                session_date=date.today().isoformat(),
                price=110.0,
                split_dates=[split_date],
            )
            quote["corporate_actions_verified"] = True
            quote["observations"].insert(
                0,
                {
                    "exchange_session_date": baseline_date,
                    "observed_at": f"{baseline_date}T20:00:00+00:00",
                    "price": 200.0,
                    "price_basis": "unadjusted",
                },
            )

            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            self.assertFalse(result["flag"])
            self.assertEqual(result["reason"], "baseline reestablished after stock split")
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection:
                updated = connection.execute(
                    "SELECT baseline_price, baseline_session_date FROM watched_symbols "
                    "WHERE company_id = (SELECT company_id FROM companies WHERE ticker = 'AAPL')"
                ).fetchone()
            self.assertEqual(updated, (110.0, date.today().isoformat()))

    def test_split_before_baseline_with_partial_coverage_is_coverage_error(self):
        """A split before the baseline must not be mistaken for an in-window split."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            baseline_date = (date.today() - timedelta(days=40)).isoformat()
            split_date = (date.fromisoformat(baseline_date) - timedelta(days=5)).isoformat()
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?, 1)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 100.0, baseline_date),
                )

            fetch_start = date.today() - timedelta(days=30)
            quote = {
                "ticker": "AAPL",
                "company": "Apple Inc.",
                "currency": "USD",
                "price_hint": 2,
                "price_basis": "unadjusted",
                "split_dates": [split_date],
                "source_name": "yahoo finance",
                "source_url": "https://query1.finance.yahoo.com",
                "observations": [
                    {
                        "exchange_session_date": fetch_start.isoformat(),
                        "observed_at": f"{fetch_start.isoformat()}T20:00:00+00:00",
                        "price": 50.0,
                        "price_basis": "unadjusted",
                    },
                    {
                        "exchange_session_date": date.today().isoformat(),
                        "observed_at": f"{date.today().isoformat()}T20:00:00+00:00",
                        "price": 55.0,
                        "price_basis": "unadjusted",
                    },
                ],
            }

            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            self.assertFalse(result["flag"])
            self.assertTrue(result["coverage_error"])
            self.assertNotEqual(result["reason"], "baseline reestablished after stock split")

            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection:
                baseline = connection.execute(
                    """
                    SELECT baseline_price, baseline_session_date
                    FROM watched_symbols
                    WHERE company_id = (SELECT company_id FROM companies WHERE ticker = ?)
                    """,
                    ("AAPL",),
                ).fetchone()
            self.assertEqual(baseline, (100.0, baseline_date))

    def test_cached_old_split_does_not_verify_partial_provider_coverage(self):
        """An August 20 cached split does not verify October-only provider coverage."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)
            baseline_date = "2024-09-01"

            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                company_id = connection.execute(
                    "SELECT company_id FROM companies WHERE ticker = ?",
                    ("AAPL",),
                ).fetchone()[0]
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date, active)
                    VALUES (?, ?, ?, ?, 1)
                    """,
                    (company_id, datetime.now(timezone.utc).isoformat(), 100.0, baseline_date),
                )
                connection.execute(
                    """
                    INSERT INTO splits (company_id, split_date, recorded_at)
                    VALUES (?, ?, ?)
                    """,
                    (company_id, "2024-08-20", datetime.now(timezone.utc).isoformat()),
                )

            quote = {
                "ticker": "AAPL",
                "company": "Apple Inc.",
                "currency": "USD",
                "price_hint": 2,
                "price_basis": "unadjusted",
                "split_dates": [],
                "source_name": "yahoo finance",
                "source_url": "https://query1.finance.yahoo.com",
                "observations": [
                    {
                        "exchange_session_date": "2024-10-01",
                        "observed_at": "2024-10-01T20:00:00+00:00",
                        "price": 50.0,
                        "price_basis": "unadjusted",
                    },
                    {
                        "exchange_session_date": "2024-10-31",
                        "observed_at": "2024-10-31T20:00:00+00:00",
                        "price": 55.0,
                        "price_basis": "unadjusted",
                    },
                ],
            }

            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=2.0,
                    database_path=database_path,
                )

            self.assertFalse(result["flag"])
            self.assertTrue(result["coverage_error"])
            self.assertNotEqual(result["reason"], "baseline reestablished after stock split")

            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection:
                baseline = connection.execute(
                    """
                    SELECT baseline_price, baseline_session_date
                    FROM watched_symbols
                    WHERE company_id = (SELECT company_id FROM companies WHERE ticker = ?)
                    """,
                    ("AAPL",),
                ).fetchone()
            self.assertEqual(baseline, (100.0, baseline_date))


if __name__ == "__main__":
    unittest.main()

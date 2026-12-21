"""Test that older exchange sessions are rejected and do not update baselines."""
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import stock_watcher as watcher


class OlderSessionRejectionTests(unittest.TestCase):
    """Verify that watch-check rejects older or same-session quotes."""

    def _create_quote(self, session_date: str, price: float) -> dict:
        """Create a minimal quote for testing."""
        timestamp = int(datetime(2024, 1, 3, 17, tzinfo=timezone.utc).timestamp())
        return {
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
                    "exchange_session_date": session_date,
                    "observed_at": f"{session_date}T20:00:00+00:00",
                    "price": price,
                    "price_basis": "unadjusted",
                }
            ],
        }

    def test_older_session_is_rejected_and_does_not_update_baseline(self):
        """Verify that an older session date returns older_session=True and flag=False."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL in the watchlist with an initial baseline
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 150.0, "2024-01-10"),
                )

            # Mock fetch_stock_history to return an older session
            newer_quote = self._create_quote("2024-01-10", 150.0)
            older_quote = self._create_quote("2024-01-09", 149.0)

            with patch.object(
                watcher, "fetch_stock_history", return_value=older_quote
            ):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=3.0,
                    database_path=database_path,
                )

            # Verify the response indicates an older session
            self.assertTrue(result.get("older_session"))
            self.assertFalse(result.get("flag"))
            self.assertIsNone(result.get("net_change"))
            self.assertIsNone(result.get("percent_change"))
            self.assertEqual(result.get("reason"), "older exchange session than current baseline")

            # Verify baseline is NOT updated
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection:
                row = connection.execute(
                    """
                    SELECT baseline_price, baseline_session_date
                    FROM watched_symbols
                    WHERE company_id = (SELECT company_id FROM companies WHERE ticker = ?)
                    """,
                    ("AAPL",),
                ).fetchone()
            self.assertEqual(row[0], 150.0)
            self.assertEqual(row[1], "2024-01-10")

    def test_same_session_is_rejected(self):
        """Verify that a same-session quote returns same_session=True and flag=False."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL in the watchlist with an initial baseline
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 150.0, "2024-01-10"),
                )

            # Mock fetch_stock_history to return the same session
            same_quote = self._create_quote("2024-01-10", 150.5)

            with patch.object(
                watcher, "fetch_stock_history", return_value=same_quote
            ):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=3.0,
                    database_path=database_path,
                )

            # Verify the response indicates same session
            self.assertTrue(result.get("same_session"))
            self.assertFalse(result.get("flag"))
            self.assertIsNone(result.get("net_change"))
            self.assertIsNone(result.get("percent_change"))

    def test_newer_session_updates_baseline_when_above_threshold(self):
        """Verify that a strictly newer session triggers an alert and updates baseline."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)

            # Register AAPL in the watchlist with an initial baseline
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO watched_symbols (company_id, added_at, baseline_price, baseline_session_date)
                    VALUES ((SELECT company_id FROM companies WHERE ticker = ?), ?, ?, ?)
                    """,
                    ("AAPL", datetime.now(timezone.utc).isoformat(), 150.0, "2024-01-10"),
                )

            # Mock fetch_stock_history to return a newer session with significant change
            newer_quote = self._create_quote("2024-01-11", 155.0)
            newer_quote["observations"].insert(
                0,
                {
                    "exchange_session_date": "2024-01-10",
                    "observed_at": "2024-01-10T20:00:00+00:00",
                    "price": 150.0,
                    "price_basis": "unadjusted",
                },
            )

            with patch.object(
                watcher, "fetch_stock_history", return_value=newer_quote
            ):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=3.0,
                    database_path=database_path,
                )

            # Verify the response indicates an alert
            self.assertTrue(result.get("flag"))
            self.assertFalse(result.get("older_session", False))
            self.assertFalse(result.get("same_session", False))
            self.assertAlmostEqual(result.get("net_change"), 5.0)
            self.assertAlmostEqual(result.get("percent_change"), 100.0 * 5.0 / 150.0)

            # Verify baseline IS updated
            with watcher.closing(watcher.sqlite3.connect(database_path)) as connection:
                row = connection.execute(
                    """
                    SELECT baseline_price, baseline_session_date
                    FROM watched_symbols
                    WHERE company_id = (SELECT company_id FROM companies WHERE ticker = ?)
                    """,
                    ("AAPL",),
                ).fetchone()
            self.assertEqual(row[0], 155.0)
            self.assertEqual(row[1], "2024-01-11")

    def test_zero_baseline_returns_no_percentage_alert(self):
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            database_path = watcher.initialize_project(project_dir, fixture_mode=False)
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
                        ?, 1, 0.0, ?
                    )
                    """,
                    ("AAPL", captured_at, (date.today() - timedelta(days=1)).isoformat()),
                )

            quote = self._create_quote(date.today().isoformat(), 5.0)
            with patch.object(watcher, "fetch_stock_history", return_value=quote):
                result = watcher.check_watched_symbol(
                    resolved={"ticker": "AAPL"},
                    threshold_percent=3.0,
                    database_path=database_path,
                )

            self.assertFalse(result["flag"])
            self.assertIsNone(result["percent_change"])
            self.assertEqual(result["net_change"], 5.0)
            self.assertIn("baseline close is zero", result["reason"])


if __name__ == "__main__":
    unittest.main()

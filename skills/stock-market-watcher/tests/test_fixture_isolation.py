"""Test that fixture and live data are isolated and do not collide."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from scripts import stock_watcher as watcher


class FixtureIsolationTests(unittest.TestCase):
    """Verify that fixture mode uses separate directories and does not pollute live state."""

    def test_fixture_isolation_separate_directories(self):
        """Fixture mode uses .state_fixture/ and reports_fixture/, not .state/ and reports/."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)

            # Initialize with fixture_mode=True
            fixture_db = watcher.initialize_project(project_dir, fixture_mode=True)

            # Initialize with fixture_mode=False (live)
            live_db = watcher.initialize_project(project_dir, fixture_mode=False)

            # Verify database paths are different
            self.assertNotEqual(fixture_db, live_db)
            self.assertIn(".state_fixture", str(fixture_db))
            self.assertIn(".state", str(live_db))
            self.assertNotIn("_fixture", str(live_db))

            # Verify directories exist
            self.assertTrue((project_dir / ".state_fixture").exists())
            self.assertTrue((project_dir / ".state").exists())
            self.assertTrue((project_dir / "reports_fixture").exists())
            self.assertTrue((project_dir / "reports").exists())

    def test_fixture_then_live_in_same_directory_no_collision(self):
        """Running fixture walkthrough then live price command uses separate databases."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)

            # Fixture mode: insert a snapshot for AAPL
            fixture_db = watcher.initialize_project(project_dir, fixture_mode=True)
            with watcher.closing(sqlite3.connect(fixture_db)) as connection, connection:
                connection.execute(
                    "INSERT INTO companies (name, ticker, created_at) VALUES (?, ?, ?)",
                    ("Apple Inc.", "AAPL", datetime.now(timezone.utc).isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO snapshots (
                        company_id, captured_at, observed_at, exchange_session_date, price,
                        currency, price_basis, source_name, source_url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        1,
                        datetime.now(timezone.utc).isoformat(),
                        "2024-01-03T20:00:00+00:00",
                        "2024-01-03",
                        100.0,
                        "USD",
                        "unadjusted",
                        "fixture",
                        None,
                    ),
                )

            # Live mode: should have its own database
            live_db = watcher.initialize_project(project_dir, fixture_mode=False)

            # Verify fixture snapshot is NOT in live database
            with watcher.closing(sqlite3.connect(live_db)) as connection:
                live_rows = connection.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
            self.assertEqual(live_rows, 0, "Live database should not contain fixture snapshots")

            # Verify fixture database still has its snapshot
            with watcher.closing(sqlite3.connect(fixture_db)) as connection:
                fixture_rows = connection.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
            self.assertEqual(fixture_rows, 1, "Fixture database should retain its snapshot")

    def test_live_snapshots_retain_source_name_and_url(self):
        """Live snapshots include source_name='yahoo finance' and source_url from fetch."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            live_db = watcher.initialize_project(project_dir, fixture_mode=False)

            # Create a mock quote with source metadata
            quote = {
                "ticker": "AAPL",
                "company": "Apple Inc.",
                "currency": "USD",
                "price_hint": 2,
                "price_basis": "unadjusted",
                "split_dates": [],
                "source_name": "yahoo finance",
                "source_url": "https://query1.finance.yahoo.com/v10/finance/quoteSummary/AAPL",
                "observations": [
                    {
                        "exchange_session_date": "2024-01-03",
                        "observed_at": "2024-01-03T20:00:00+00:00",
                        "price": 185.5,
                        "price_basis": "unadjusted",
                    }
                ],
            }

            # Merge quote with observation (as done in check_watched_symbol)
            latest = quote["observations"][0]
            merged_quote = {**quote, **latest}

            # Store the snapshot with source metadata
            watcher.store_snapshot(
                quote=merged_quote,
                database_path=live_db,
                source_name="yahoo finance",
                source_url="https://query1.finance.yahoo.com/v10/finance/quoteSummary/AAPL",
            )

            # Verify source metadata was stored
            with watcher.closing(sqlite3.connect(live_db)) as connection:
                row = connection.execute(
                    "SELECT source_name, source_url FROM snapshots WHERE company_id = 1"
                ).fetchone()

            self.assertIsNotNone(row)
            self.assertEqual(row[0], "yahoo finance")
            self.assertEqual(row[1], "https://query1.finance.yahoo.com/v10/finance/quoteSummary/AAPL")

    def test_fixture_snapshots_retain_fixture_marker(self):
        """Fixture snapshots include source_name='fixture' and NULL source_url."""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            fixture_db = watcher.initialize_project(project_dir, fixture_mode=True)

            # Create a fixture quote
            fixture_quote = {
                "ticker": "AAPL",
                "company": "Apple Inc.",
                "currency": "USD",
                "price_hint": 2,
                "price_basis": "unadjusted",
                "split_dates": [],
                "observations": [
                    {
                        "exchange_session_date": "2024-01-03",
                        "observed_at": "2024-01-03T20:00:00+00:00",
                        "price": 100.0,
                        "price_basis": "unadjusted",
                    }
                ],
            }

            # Merge quote with observation (as done in check_watched_symbol)
            latest = fixture_quote["observations"][0]
            merged_quote = {**fixture_quote, **latest}

            # Store fixture snapshot with fixture source marker
            watcher.store_snapshot(
                quote=merged_quote,
                database_path=fixture_db,
                source_name="fixture",
                source_url=None,
            )

            # Verify fixture marker is retained
            with watcher.closing(sqlite3.connect(fixture_db)) as connection:
                row = connection.execute(
                    "SELECT source_name, source_url FROM snapshots WHERE company_id = 1"
                ).fetchone()

            self.assertIsNotNone(row)
            self.assertEqual(row[0], "fixture")
            self.assertIsNone(row[1])


if __name__ == "__main__":
    unittest.main()

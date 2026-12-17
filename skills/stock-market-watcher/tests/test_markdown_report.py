import tempfile
import unittest
from datetime import date
from pathlib import Path

from scripts import stock_watcher as watcher


class MarkdownReportTests(unittest.TestCase):
    def test_generated_markdown_reports_preserve_offline_provenance(self):
        quote = {
            "ticker": "AAPL",
            "company": "Apple Inc.",
            "currency": "USD",
            "exchange": "NasdaqGS",
            "price_hint": 2,
            "price_basis": "unadjusted",
            "split_dates": [],
            "source_name": "yahoo finance",
            "source_url": "https://query1.finance.yahoo.com/v8/finance/chart/AAPL",
            "retrieved_at": "2024-01-03T20:30:00+00:00",
            "observations": [
                {
                    "exchange_session_date": "2024-01-02",
                    "observed_at": "2024-01-02T21:00:00+00:00",
                    "price": 100.0,
                    "price_basis": "unadjusted",
                },
                {
                    "exchange_session_date": "2024-01-03",
                    "observed_at": "2024-01-03T21:00:00+00:00",
                    "price": 101.0,
                    "price_basis": "unadjusted",
                },
            ],
        }

        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory)
            performance = watcher.write_report(
                quote,
                report_dir,
                date(2024, 1, 2),
                date(2024, 1, 3),
                moves=[],
            ).read_text(encoding="utf-8")
            watch = watcher.write_watch_check_report(
                report_dir,
                "AAPL",
                "Apple Inc.",
                {
                    "new_session_date": "2024-01-03",
                    "new_price": 101.0,
                    "baseline_established": False,
                    "percent_change": 1.0,
                    "net_change": 1.0,
                    "flag": False,
                    "reason": None,
                },
                3.0,
                "USD",
                {
                    "source_name": "yahoo finance",
                    "source_url": "https://query1.finance.yahoo.com/v8/finance/chart/AAPL",
                    "exchange": "NasdaqGS",
                    "currency": "USD",
                    "retrieved_at": "2024-01-03T20:30:00+00:00",
                    "latest_observed_at": "2024-01-03T21:00:00+00:00",
                    "basis": "unadjusted",
                    "freshness": "Stale (latest exchange session: 2024-01-03)",
                },
            ).read_text(encoding="utf-8")
            error = watcher.write_error_report(
                report_dir,
                "AAPL",
                "Provider returned no observations.",
                ticker="AAPL",
                baseline_unchanged=True,
            ).read_text(encoding="utf-8")

        for report in (performance, watch, error):
            self.assertIn("Source:", report)
            self.assertIn("Data freshness:", report)

        self.assertIn("Ticker: AAPL", performance)
        self.assertIn("Exchange: NasdaqGS", performance)
        self.assertIn("Currency: USD", performance)
        self.assertIn("Price basis: unadjusted", performance)
        self.assertIn("Quote/retrieval timestamp: 2024-01-03T20:30:00+00:00", performance)
        self.assertIn("https://query1.finance.yahoo.com/v8/finance/chart/AAPL", performance)
        self.assertIn("2024-01-02T21:00:00+00:00", performance)
        self.assertIn("2024-01-03T21:00:00+00:00", performance)
        self.assertIn("Stale", performance)

        self.assertIn("Exchange: NasdaqGS", watch)
        self.assertIn("Ticker: AAPL", watch)
        self.assertIn("Currency: USD", watch)
        self.assertIn("Price basis: unadjusted", watch)
        self.assertIn("Source name: yahoo finance", watch)
        self.assertIn("Source URL: https://query1.finance.yahoo.com/v8/finance/chart/AAPL", watch)
        self.assertIn("Quote/retrieval timestamp: 2024-01-03T20:30:00+00:00", watch)
        self.assertIn("Latest observation timestamp: 2024-01-03T21:00:00+00:00", watch)
        self.assertIn("Stale", watch)
        self.assertIn("Alert: no", watch)

        self.assertIn("Resolved ticker: AAPL", error)
        self.assertIn("Exchange: Unavailable", error)
        self.assertIn("Currency: Unavailable", error)
        self.assertIn("Price basis: Unavailable", error)
        self.assertIn("Data freshness: Unavailable", error)

    def test_error_report_preserves_unavailable_provenance_status(self):
        with tempfile.TemporaryDirectory() as directory:
            report = watcher.write_error_report(
                Path(directory),
                "Apple",
                "No market data returned.",
                ticker="AAPL",
                baseline_unchanged=True,
            ).read_text(encoding="utf-8")

        self.assertIn("Resolved ticker: AAPL", report)
        self.assertIn("Exchange: Unavailable", report)
        self.assertIn("Currency: Unavailable", report)
        self.assertIn("Price basis: Unavailable", report)
        self.assertIn("Data freshness: Unavailable", report)

    def test_report_refuses_missing_currency_and_mixed_price_bases(self):
        base_quote = {
            "ticker": "AAPL",
            "company": "Apple Inc.",
            "currency": "USD",
            "exchange": "NasdaqGS",
            "price_hint": 2,
            "price_basis": "unadjusted",
            "source_name": "yahoo finance",
            "source_url": "https://query1.finance.yahoo.com",
            "retrieved_at": "2024-01-03T20:30:00+00:00",
            "observations": [
                {
                    "exchange_session_date": "2024-01-03",
                    "observed_at": "2024-01-03T21:00:00+00:00",
                    "price": 101.0,
                    "price_basis": "unadjusted",
                }
            ],
        }

        with tempfile.TemporaryDirectory() as directory:
            missing_currency = dict(base_quote)
            missing_currency["currency"] = ""
            with self.assertRaisesRegex(ValueError, "without a currency"):
                watcher.write_report(
                    missing_currency,
                    Path(directory),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                )

            mixed_basis = dict(base_quote)
            mixed_basis["observations"] = [
                {
                    "exchange_session_date": "2024-01-03",
                    "observed_at": "2024-01-03T21:00:00+00:00",
                    "price": 101.0,
                    "price_basis": "split-adjusted",
                }
            ]
            with self.assertRaisesRegex(ValueError, "incompatible price bases"):
                watcher.write_report(
                    mixed_basis,
                    Path(directory),
                    date(2024, 1, 3),
                    date(2024, 1, 3),
                )

    def test_cli_and_reports_display_native_currency(self):
        quote = {
            "ticker": "AAPL",
            "company": "Apple Inc.",
            "currency": "USD",
            "exchange": "NasdaqGS",
            "price_hint": 2,
            "price_basis": "unadjusted",
            "split_dates": [],
            "source_name": "yahoo finance",
            "source_url": "https://query1.finance.yahoo.com",
            "retrieved_at": "2024-01-03T20:00:00+00:00",
            "observations": [
                {
                    "exchange_session_date": "2024-01-02",
                    "observed_at": "2024-01-02T20:00:00+00:00",
                    "price": 100.0,
                    "price_basis": "unadjusted",
                },
                {
                    "exchange_session_date": "2024-01-03",
                    "observed_at": "2024-01-03T20:00:00+00:00",
                    "price": 101.0,
                    "price_basis": "unadjusted",
                },
            ],
        }

        output = watcher.format_quote(quote)
        self.assertIn("+1.00 USD", output)
        self.assertNotIn("CAD", output)

        with tempfile.TemporaryDirectory() as directory:
            report = watcher.write_report(
                quote,
                Path(directory),
                date(2024, 1, 2),
                date(2024, 1, 3),
                moves=[],
            ).read_text(encoding="utf-8")

        self.assertIn("- Currency: USD", report)
        self.assertIn("Close (USD)", report)
        self.assertIn("101.00 USD", report)

    def test_zero_starting_close_reports_percentage_as_na(self):
        quote = {
            "ticker": "TEST",
            "company": "Test Company",
            "currency": "USD",
            "exchange": "Test Exchange",
            "price_hint": 2,
            "price_basis": "unadjusted",
            "split_dates": [],
            "source_name": "yahoo finance",
            "source_url": "https://example.com/TEST",
            "retrieved_at": "2024-01-03T20:00:00+00:00",
            "observations": [
                {
                    "exchange_session_date": "2024-01-02",
                    "observed_at": "2024-01-02T20:00:00+00:00",
                    "price": 0.0,
                    "price_basis": "unadjusted",
                },
                {
                    "exchange_session_date": "2024-01-03",
                    "observed_at": "2024-01-03T20:00:00+00:00",
                    "price": 5.0,
                    "price_basis": "unadjusted",
                },
            ],
        }

        output = watcher.format_quote(quote)
        self.assertIn("percentage change N/A (starting close is zero)", output)

        with tempfile.TemporaryDirectory() as directory:
            report = watcher.write_report(
                quote,
                Path(directory),
                date(2024, 1, 2),
                date(2024, 1, 3),
                moves=[],
            ).read_text(encoding="utf-8")

        self.assertIn("- Percentage change: N/A", report)
        self.assertIn("Ticker: TEST", report)
        self.assertIn("Data freshness:", report)
        self.assertIn("Observed at (UTC)", report)

    def test_performance_report_sanitizes_ticker_filename(self):
        quote = {
            "ticker": "BAD/TICKER",
            "company": "Test Company",
            "currency": "USD",
            "price_hint": 2,
            "price_basis": "unadjusted",
            "split_dates": [],
            "observations": [
                {
                    "exchange_session_date": "2024-01-02",
                    "observed_at": "2024-01-02T20:00:00+00:00",
                    "price": 100.0,
                    "price_basis": "unadjusted",
                }
            ],
        }

        with tempfile.TemporaryDirectory() as directory:
            report = watcher.write_report(
                quote,
                Path(directory),
                date(2024, 1, 2),
                date(2024, 1, 2),
                moves=[],
            )

            self.assertEqual(report.name, f"BAD_TICKER_{date.today().strftime('%Y%m%d')}.md")
            self.assertTrue(report.is_file())


if __name__ == "__main__":
    unittest.main()

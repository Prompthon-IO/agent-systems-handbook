import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import stock_watcher as watcher


class NativeCurrencyTests(unittest.TestCase):
    def test_live_quote_keeps_provider_currency_without_extra_request(self):
        timestamp = int(datetime(2024, 1, 3, 17, tzinfo=timezone.utc).timestamp())
        response = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "currency": "USD",
                            "priceHint": 2,
                            "exchangeTimezoneName": "America/New_York",
                            "longName": "Apple Inc.",
                            "currentTradingPeriod": {
                                "regular": {"start": 1, "end": 0}
                            },
                        },
                        "timestamp": [timestamp],
                        "indicators": {"quote": [{"close": [100.0]}]},
                        "events": {},
                    }
                ]
            }
        }

        with patch.object(watcher, "fetch_json", return_value=response) as fetch_json:
            quote = watcher.fetch_stock_history(
                "Apple",
                date(2024, 1, 1),
                date(2024, 1, 5),
                resolved={"ticker": "AAPL"},
            )

        self.assertEqual(quote["currency"], "USD")
        self.assertEqual(quote["observations"][0]["price"], 100.0)
        fetch_json.assert_called_once()

    def test_fixture_quote_keeps_declared_currency_without_network(self):
        fixture_data = {
            "symbols": {
                "AAPL": {
                    "brand": "Apple",
                    "ticker": "AAPL",
                    "currency": "USD",
                    "observations": [
                        {"session_date": "2024-01-03", "price": 100.0}
                    ],
                }
            }
        }

        with patch.object(watcher, "FIXTURE_DATA", fixture_data):
            with patch.object(watcher, "fetch_json") as fetch_json:
                quote = watcher.fetch_stock_history(
                    "Apple",
                    date(2024, 1, 1),
                    date(2024, 1, 5),
                    resolved={"ticker": "AAPL"},
                )

        self.assertEqual(quote["currency"], "USD")
        fetch_json.assert_not_called()

    def test_cli_and_reports_display_native_currency(self):
        quote = {
            "ticker": "AAPL",
            "company": "Apple Inc.",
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
            report_path = watcher.write_report(
                quote,
                Path(directory),
                date(2024, 1, 2),
                date(2024, 1, 3),
                moves=[],
            )
            report = report_path.read_text(encoding="utf-8")

        self.assertIn("- Currency: USD", report)
        self.assertIn("Close (USD)", report)
        self.assertIn("101.00 USD", report)
        self.assertNotIn("CAD", report)

        watch_report = watcher.write_watch_check_report(
            Path(directory),
            "AAPL",
            "Apple Inc.",
            {
                "new_session_date": "2024-01-03",
                "new_price": 101.0,
                "baseline_established": False,
                "percent_change": 1.0,
                "net_change": 1.0,
                "flag": False,
            },
            3.0,
            "USD",
        ).read_text(encoding="utf-8")
        self.assertIn("101.00 USD", watch_report)
        self.assertNotIn("CAD", watch_report)


if __name__ == "__main__":
    unittest.main()

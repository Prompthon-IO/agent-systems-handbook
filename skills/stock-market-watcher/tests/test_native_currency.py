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


if __name__ == "__main__":
    unittest.main()

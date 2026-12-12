import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import stock_watcher as watcher


def yahoo_article(title, published, url):
    return {
        "title": title,
        "link": url,
        "publisher": "Yahoo Finance",
        "providerPublishTime": int(
            datetime.fromisoformat(published).replace(tzinfo=timezone.utc).timestamp()
        ),
        "relatedTickers": ["AAPL"],
    }


class HistoricalNewsTests(unittest.TestCase):
    def setUp(self):
        self.move_date = date(2020, 7, 31)
        self.recent = yahoo_article(
            "Recent headline", "2026-12-01", "https://finance.yahoo.com/recent"
        )
        self.historical = yahoo_article(
            "Historical headline", "2020-07-30", "https://finance.yahoo.com/historical"
        )

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_recent_results_are_not_used_for_historical_moves(self):
        with patch.object(watcher, "fetch_json", return_value={"news": [self.recent]}):
            articles = watcher.fetch_related_news("AAPL", self.move_date, "Apple Inc.")
        self.assertEqual(articles, [])

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_near_date_results_are_kept_and_deduplicated(self):
        with patch.object(
            watcher, "fetch_json", return_value={"news": [self.recent, self.historical]}
        ):
            articles = watcher.fetch_related_news("AAPL", self.move_date, "Apple Inc.")
        self.assertEqual([article["title"] for article in articles], ["Historical headline"])
        self.assertEqual(articles[0]["published_at"][:10], "2020-07-30")

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_news_window_includes_three_days_but_excludes_four(self):
        articles = [
            yahoo_article(day, day, f"https://finance.yahoo.com/{day}")
            for day in ("2020-07-27", "2020-07-28", "2020-08-03", "2020-08-04")
        ]
        with patch.object(watcher, "fetch_json", return_value={"news": articles}):
            found = watcher.fetch_related_news("AAPL", self.move_date, "Apple Inc.")
        self.assertEqual(
            {article["title"] for article in found}, {"2020-07-28", "2020-08-03"}
        )

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_failed_search_is_not_reported_as_empty_success(self):
        responses = [{"news": [self.recent]}] + [RuntimeError("unavailable")] * 20
        with patch.object(watcher, "fetch_json", side_effect=responses):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                watcher.fetch_related_news("AAPL", self.move_date)

    def test_queries_cover_window_and_handle_date_boundaries(self):
        queries = watcher.historical_news_queries("AAPL", "Apple Inc.", self.move_date)
        self.assertEqual(
            queries,
            [
                'site:finance.yahoo.com "AAPL" after:2020-07-27 before:2020-08-04',
                'site:finance.yahoo.com "Apple Inc." after:2020-07-27 before:2020-08-04',
            ],
        )
        self.assertNotIn("after:", watcher.historical_news_queries("A", "A", date.min)[0])
        self.assertNotIn("before:", watcher.historical_news_queries("A", "A", date.max)[0])

    def test_cli_news_shows_summary_without_repeated_causation_disclaimer(self):
        quote = {"ticker": "AAPL", "currency": "USD"}
        moves = [{
            "current": {"exchange_session_date": "2020-07-31"},
            "percent_change": 10.0,
            "change": 10.0,
        }]
        article = watcher.normalize_news_item(self.historical)
        article["summary"] = "The company reported stronger quarterly sales."
        output = "\n".join(watcher.format_move_news(
            quote, moves, {"2020-07-31": [article]}, {}
        ))
        self.assertIn("Historical headline", output)
        self.assertIn("The company reported stronger quarterly sales.", output)
        self.assertIn("(+10.00 USD)", output)
        self.assertIn("1 day(s) before the move", output)
        self.assertNotIn("proof of causation", output)

    def test_cli_preserves_unverified_timing_and_missing_summary(self):
        quote = {"ticker": "AAPL", "currency": "USD"}
        moves = [{
            "current": {"exchange_session_date": "2020-07-31"},
            "percent_change": 10.0,
            "change": 10.0,
        }]
        article = watcher.normalize_news_item(self.recent)
        output = "\n".join(watcher.format_move_news(
            quote, moves, {"2020-07-31": [article]}, {}
        ))
        self.assertIn("outside the preferred three-day window", output)
        self.assertIn("relevance to this move is unverified", output)
        self.assertIn("Summary: Not provided by Yahoo Finance", output)

    def test_report_and_cli_indicate_missing_or_unverified_news(self):
        quote = {
            "ticker": "AAPL",
            "company": "Apple Inc.",
            "currency": "USD",
            "price_hint": 2,
            "observations": [
                {"exchange_session_date": "2020-07-30", "price": 100},
                {"exchange_session_date": "2020-07-31", "price": 110},
            ],
        }
        moves = watcher.significant_moves(quote)
        article = watcher.normalize_news_item(self.historical)
        self.assertIsNotNone(article)
        with tempfile.TemporaryDirectory() as directory:
            path = watcher.write_report(
                quote, Path(directory), date(2020, 7, 30), self.move_date, moves, {}, {}
            )
            report = path.read_text(encoding="utf-8")
            cli = "\n".join(watcher.format_move_news(quote, moves, {}, {}))
            for output in (report, cli):
                self.assertIn("No near-date news candidate", output)
                self.assertIn("after:2020-07-27 before:2020-08-04", output)

            news = {"2020-07-31": [article]}
            report = watcher.write_report(
                quote, Path(directory), date(2020, 7, 30), self.move_date, moves, news, {}
            ).read_text(encoding="utf-8")
            cli = "\n".join(watcher.format_move_news(quote, moves, news, {}))
            for output in (report, cli):
                self.assertIn("Unverified candidate", output)
                self.assertIn("https://finance.yahoo.com/historical", output)
                self.assertIn("2020-07-30", output)


if __name__ == "__main__":
    unittest.main()

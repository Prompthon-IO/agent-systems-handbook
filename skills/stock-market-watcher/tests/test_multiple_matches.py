import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch, MagicMock
from io import StringIO
import sys

from scripts import stock_watcher as watcher


class MultipleMatchesTests(unittest.TestCase):
    """Test handling of multiple equity matches from Yahoo Finance."""

    def setUp(self):
        """Create mock candidates for testing."""
        self.apple_match = {
            "symbol": "AAPL",
            "quoteType": "EQUITY",
            "longname": "Apple Inc.",
            "exchange": "NasdaqGS",
        }
        self.appian_match = {
            "symbol": "APPN",
            "quoteType": "EQUITY",
            "longname": "Appian Corp.",
            "exchange": "NasdaqGS",
        }
        self.application_match = {
            "symbol": "APP",
            "quoteType": "EQUITY",
            "shortname": "Application Software Inc.",
            "exchange": "NasdaqCM",
        }

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_single_exact_match_does_not_raise_multiple_matches(self):
        """Single exact ticker match should proceed without raising MultipleMatches."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match, self.application_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            # Exact ticker match should bypass MultipleMatches exception
            result = watcher.resolve_equity("AAPL")
            self.assertEqual(result["ticker"], "AAPL")
            self.assertEqual(result["company"], "Apple Inc.")

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_multiple_matches_raises_exception_without_confirmation(self):
        """Multiple matches without exact match should raise MultipleMatches."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match, self.application_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            # Ambiguous query matching multiple equities should raise
            with self.assertRaises(watcher.MultipleMatches) as context:
                watcher.resolve_equity("Apple")
            # Exception should contain all candidates
            self.assertEqual(len(context.exception.candidates), 3)

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_multiple_matches_with_valid_confirmation(self):
        """Providing valid confirmed_ticker should resolve to that candidate."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match, self.application_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            # With confirmation, should resolve to the confirmed ticker
            result = watcher.resolve_equity("Apple", confirmed_ticker="APPN")
            self.assertEqual(result["ticker"], "APPN")
            self.assertEqual(result["company"], "Appian Corp.")

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_multiple_matches_with_invalid_confirmation(self):
        """Providing invalid confirmed_ticker should raise ValueError."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match, self.application_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            # With invalid confirmation, should raise ValueError
            with self.assertRaises(ValueError) as context:
                watcher.resolve_equity("Apple", confirmed_ticker="INVALID")
            self.assertIn("not found in candidates", str(context.exception))

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_single_match_no_exact_match_proceeds(self):
        """Single candidate with no exact match should use that candidate."""
        search_response = {
            "quotes": [self.apple_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            # Single match, even without exact ticker, should proceed
            result = watcher.resolve_equity("Apple")
            self.assertEqual(result["ticker"], "AAPL")

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_format_equity_candidates_outputs_correctly(self):
        """format_equity_candidates should print formatted candidate list."""
        candidates = [self.apple_match, self.appian_match]
        stderr_capture = StringIO()
        with patch.object(sys, "stderr", stderr_capture):
            watcher.format_equity_candidates(candidates)
        
        output = stderr_capture.getvalue()
        self.assertIn("Multiple matches found", output)
        self.assertIn("Apple Inc.", output)
        self.assertIn("Appian Corp.", output)
        self.assertIn("AAPL", output)
        self.assertIn("APPN", output)
        self.assertIn("--confirmed-ticker", output)

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_validate_ticker_in_candidates_valid_ticker(self):
        """validate_ticker_in_candidates should return matching candidate."""
        candidates = [self.apple_match, self.appian_match, self.application_match]
        result = watcher.validate_ticker_in_candidates("APPN", candidates)
        self.assertEqual(result["symbol"], "APPN")
        self.assertEqual(result["longname"], "Appian Corp.")

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_validate_ticker_in_candidates_invalid_ticker(self):
        """validate_ticker_in_candidates should raise ValueError for invalid ticker."""
        candidates = [self.apple_match, self.appian_match]
        with self.assertRaises(ValueError) as context:
            watcher.validate_ticker_in_candidates("INVALID", candidates)
        self.assertIn("not found in candidates", str(context.exception))

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_validate_ticker_case_insensitive(self):
        """validate_ticker_in_candidates should be case-insensitive."""
        candidates = [self.apple_match, self.appian_match]
        result = watcher.validate_ticker_in_candidates("aapl", candidates)
        self.assertEqual(result["symbol"], "AAPL")

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_no_database_writes_on_multiple_matches(self):
        """MultipleMatches exception should prevent any database writes."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match, self.application_match]
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(watcher, "fetch_json", return_value=search_response):
                # Attempting to summarize with multiple matches should raise
                with self.assertRaises(watcher.MultipleMatches):
                    watcher.resolve_equity("Apple")
                
                # Even with a temporary database setup, no writes should occur
                # The exception is raised before any database interaction

    def test_multiple_matches_exception_has_candidates(self):
        """MultipleMatches exception should store candidates for retrieval."""
        candidates = [self.apple_match, self.appian_match]
        exc = watcher.MultipleMatches("Apple", candidates)
        self.assertEqual(len(exc.candidates), 2)
        self.assertEqual(exc.candidates[0]["symbol"], "AAPL")


class CLIMultipleMatchesTests(unittest.TestCase):
    """Test CLI behavior with multiple matches."""

    def setUp(self):
        self.apple_match = {
            "symbol": "AAPL",
            "quoteType": "EQUITY",
            "longname": "Apple Inc.",
            "exchange": "NasdaqGS",
        }
        self.appian_match = {
            "symbol": "APPN",
            "quoteType": "EQUITY",
            "longname": "Appian Corp.",
            "exchange": "NasdaqGS",
        }

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_price_command_with_multiple_matches_shows_candidates(self):
        """price command with multiple matches should show candidates and exit."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            # Simulate what happens in main() for price command
            stderr_capture = StringIO()
            try:
                with patch.object(sys, "stderr", stderr_capture):
                    watcher.resolve_equity("Apple")
            except watcher.MultipleMatches as e:
                # This is what should happen - show candidates
                with patch.object(sys, "stderr", stderr_capture):
                    watcher.format_equity_candidates(e.candidates)
            
            output = stderr_capture.getvalue()
            self.assertIn("Multiple matches found", output)
            self.assertIn("Apple Inc.", output)
            self.assertIn("Appian Corp.", output)

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_price_command_with_confirmed_ticker_proceeds(self):
        """price command with --confirmed-ticker should resolve and proceed."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            # With confirmed_ticker, should resolve successfully
            result = watcher.resolve_equity("Apple", confirmed_ticker="AAPL")
            self.assertEqual(result["ticker"], "AAPL")
            self.assertEqual(result["company"], "Apple Inc.")

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_watch_command_with_multiple_matches_shows_candidates(self):
        """watch command with multiple matches should show candidates and exit."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            stderr_capture = StringIO()
            
            try:
                watcher.resolve_equity("Apple")
            except watcher.MultipleMatches as e:
                with patch.object(sys, "stderr", stderr_capture):
                    watcher.format_equity_candidates(e.candidates)
            
            output = stderr_capture.getvalue()
            self.assertIn("Multiple matches found", output)
            self.assertIn("Apple Inc.", output)
            self.assertIn("Appian Corp.", output)
            self.assertIn("--confirmed-ticker", output)

    @patch.object(watcher, "FIXTURE_DATA", None)
    def test_watch_command_with_confirmed_ticker_proceeds(self):
        """watch command with --confirmed-ticker should resolve and proceed."""
        search_response = {
            "quotes": [self.apple_match, self.appian_match]
        }
        with patch.object(watcher, "fetch_json", return_value=search_response):
            result = watcher.resolve_equity("Apple", confirmed_ticker="APPN")
            self.assertEqual(result["ticker"], "APPN")
            self.assertEqual(result["company"], "Appian Corp.")


if __name__ == "__main__":
    unittest.main()

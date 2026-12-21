#!/usr/bin/env python3

import argparse
import calendar
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import errno
import json
import re
import sqlite3
import statistics
import sys
import time as retry_time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# Runtime paths are relative to the caller's working directory, not the skill.
STATE_DIR_NAME = ".state"
STATE_DIR_FIXTURE = ".state_fixture"
REPORTS_DIR_NAME = "reports"
REPORTS_DIR_FIXTURE = "reports_fixture"
DATABASE_NAME = "stock_market_watcher.db"
TOP_PRICE_CHANGE_COUNT = 3
NEWS_DATE_WINDOW_DAYS = 3


YAHOO_QUERY_HOSTS = (
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
)


class MultipleMatches(Exception):
    """Raised when multiple equity candidates match the brand query."""
    def __init__(self, brand: str, candidates: list):
        self.brand = brand
        self.candidates = candidates
        super().__init__(
            f"Multiple equity candidates found for {brand!r}; "
            f"use --confirmed-ticker to specify which one."
        )


# Create the tables used for companies, price snapshots, news, and watched symbols.
SCHEMA = """
-- Store each tracked company and its unique ticker.
CREATE TABLE IF NOT EXISTS companies (
    company_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    ticker TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

-- Keep timestamped price observations linked to their company.
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    captured_at TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    exchange_session_date TEXT NOT NULL,
    price REAL NOT NULL,
    currency TEXT NOT NULL,
    exchange TEXT NOT NULL DEFAULT 'Unavailable',
    price_basis TEXT NOT NULL DEFAULT 'unadjusted'
        CHECK (price_basis IN ('split-adjusted', 'unadjusted')),
    source_name TEXT NOT NULL DEFAULT 'yahoo finance'
        CHECK (source_name IN ('yahoo finance', 'fixture')),
    source_url TEXT,
    FOREIGN KEY (company_id) REFERENCES companies(company_id),
    UNIQUE(company_id, exchange_session_date, currency, price_basis)
);

-- Associate published news items with Yahoo-linked snapshots.
CREATE TABLE IF NOT EXISTS news_items (
    news_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL,
    published_at TEXT,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    summary TEXT,
    FOREIGN KEY (snapshot_id) REFERENCES snapshots(snapshot_id)
);

-- Symbols explicitly requested for ongoing tracking. Summaries do not write here.
CREATE TABLE IF NOT EXISTS watched_symbols (
    watch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    added_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    baseline_price REAL,
    baseline_session_date TEXT,
    UNIQUE(company_id),
    FOREIGN KEY (company_id) REFERENCES companies(company_id)
);

-- Store historical split events by company to detect splits outside the current fetch window.
CREATE TABLE IF NOT EXISTS splits (
    split_id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    split_date TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE(company_id, split_date),
    FOREIGN KEY (company_id) REFERENCES companies(company_id)
);
"""


def initialize_project(project_root: Path | None = None, fixture_mode: bool = False) -> Path:
    """Create runtime folders and initialize the SQLite database.
    
    When fixture_mode is True, uses separate .state_fixture/ and reports_fixture/ directories
    to keep tutorial/fixture data isolated from live market data.
    """
    root = (project_root if project_root is not None else Path.cwd()).resolve()
    state_dir = root / (STATE_DIR_FIXTURE if fixture_mode else STATE_DIR_NAME)
    reports_dir = root / (REPORTS_DIR_FIXTURE if fixture_mode else REPORTS_DIR_NAME)

    state_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    database_path = state_dir / DATABASE_NAME

    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.executescript(SCHEMA)
        for table_name in ("snapshots", "news_items", "watched_symbols"):
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()
            if exists:
                columns = {
                    row[1]
                    for row in connection.execute(f"PRAGMA table_info({table_name})")
                }
                if "source_id" in columns:
                    connection.execute(f"ALTER TABLE {table_name} DROP COLUMN source_id")
        connection.execute("DROP TABLE IF EXISTS sources")
        connection.execute("PRAGMA foreign_keys = ON")

        snapshot_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(snapshots)")
        }
        if "exchange_session_date" not in snapshot_columns:
            connection.execute(
                "ALTER TABLE snapshots ADD COLUMN exchange_session_date TEXT"
            )
            connection.execute(
                """
                UPDATE snapshots
                SET exchange_session_date = substr(observed_at, 1, 10)
                WHERE exchange_session_date IS NULL
                """
            )
        if "price_basis" not in snapshot_columns:
            connection.execute(
                "ALTER TABLE snapshots ADD COLUMN price_basis TEXT "
                "NOT NULL DEFAULT 'unadjusted' "
                "CHECK (price_basis IN ('split-adjusted', 'unadjusted'))"
            )
        if "exchange" not in snapshot_columns:
            connection.execute(
                "ALTER TABLE snapshots ADD COLUMN exchange TEXT "
                "NOT NULL DEFAULT 'Unavailable'"
            )

        watch_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(watched_symbols)")
        }
        if "ticker" in watch_columns:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute(
                "ALTER TABLE watched_symbols RENAME TO watched_symbols_legacy"
            )
            connection.execute(
                """
                CREATE TABLE watched_symbols (
                    watch_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_id INTEGER NOT NULL,
                    added_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    baseline_price REAL,
                    baseline_session_date TEXT,
                    UNIQUE(company_id),
                    FOREIGN KEY (company_id) REFERENCES companies(company_id)
                )
                """
            )
            connection.execute(
                """
                INSERT INTO watched_symbols (
                    company_id, added_at, active,
                    baseline_price, baseline_session_date
                )
                SELECT company_id, added_at, active,
                       baseline_price, baseline_session_date
                FROM watched_symbols_legacy
                """
            )
            connection.execute("DROP TABLE watched_symbols_legacy")
            connection.execute("PRAGMA foreign_keys = ON")

        watch_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(watched_symbols)")
        }
        if "baseline_price" not in watch_columns:
            connection.execute("ALTER TABLE watched_symbols ADD COLUMN baseline_price REAL")
        if "baseline_session_date" not in watch_columns:
            connection.execute("ALTER TABLE watched_symbols ADD COLUMN baseline_session_date TEXT")

        splits_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='splits'"
        ).fetchone()
        if not splits_exists:
            connection.execute(
                """
                CREATE TABLE splits (
                    split_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_id INTEGER NOT NULL,
                    split_date TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    UNIQUE(company_id, split_date),
                    FOREIGN KEY (company_id) REFERENCES companies(company_id)
                )
                """
            )

        connection.execute(
            """
            DELETE FROM snapshots
            WHERE snapshot_id NOT IN (
                SELECT MIN(snapshot_id)
                FROM snapshots
                GROUP BY company_id, exchange_session_date, currency, price_basis
            )
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_snapshots_one_per_session
            ON snapshots(company_id, exchange_session_date, currency, price_basis)
            """
        )

    return database_path


def add_price_arguments(parser: argparse.ArgumentParser,
                        multiple_brands: bool = False) -> None:
    """Add the shared brand and date-range options for price summaries."""
    brand_options = {"action": "append"} if multiple_brands else {}
    parser.add_argument(
        "--brand",
        required=True,
        help="company or brand name (or stock ticker)",
        **brand_options,
    )
    parser.add_argument(
        "--confirmed-ticker",
        default=None,
        help="ticker explicitly confirmed when multiple matches exist",
    )
    parser.add_argument(
        "--months",
        type=positive_integer,
        default=1,
        help="number of calendar months to track (default: 1)",
    )
    parser.add_argument(
        "--fromdate",
        type=parse_date,
        default=datetime.now(timezone.utc).date(),
        help="end date in YYYY-MM-DD format (default: today)",
    )
    parser.add_argument(
        "--fixture",
        default=None,
        help="load local offline fixture JSON instead of Yahoo Finance",
    )


def build_parser() -> argparse.ArgumentParser:
    """Define the command-line arguments accepted by this script."""
    parser = argparse.ArgumentParser(
        description="Initialize and run the stock market watcher."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "init",
        help="initialize the .state and reports directories",
    )
    summarize_parser = commands.add_parser(
        "summarize",
        help="fetch and report historical prices without changing the watch list",
    )
    add_price_arguments(summarize_parser, multiple_brands=True)

    watch_parser = commands.add_parser(
        "watch",
        help="resolve and confirm a symbol, then add it to the watch registry",
    )
    watch_parser.add_argument(
        "--brand",
        required=True,
        help="company or brand name (or stock ticker)",
    )
    watch_parser.add_argument(
        "--confirmed-ticker",
        required=True,
        help="ticker explicitly confirmed against Yahoo Finance",
    )
    watch_parser.add_argument(
        "--fixture",
        default=None,
        help="load local offline fixture JSON instead of Yahoo Finance",
    )

    # Backward-compatible alias: price performs summary only and never watches.
    price_parser = commands.add_parser(
        "price",
        help="fetch the latest available stock price for a brand or company",
    )
    add_price_arguments(price_parser, multiple_brands=True)

    check_parser = commands.add_parser(
        "watch-check",
        help="check a watched brand against its stored baseline",
    )
    check_parser.add_argument("--brand", required=True, action="append",
                              help="watched company or brand name (or ticker)")
    check_parser.add_argument("--threshold-percent", type=percentage,
                              default=3.0,
                              help="strict absolute percentage threshold (default: 3.0)")
    check_parser.add_argument(
        "--fixture",
        default=None,
        help="load local offline fixture JSON instead of Yahoo Finance",
    )
    return parser


def percentage(value: str) -> float:
    """Parse a finite, non-negative percentage threshold."""
    try:
        number = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if number != number or number in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError("must be finite")
    if number < 0:
        raise argparse.ArgumentTypeError("must be greater than or equal to zero")
    return number


def positive_integer(value: str) -> int:
    """Parse a positive integer argument."""
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive whole number") from error
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return number


def parse_date(value: str) -> date:
    """Parse an ISO calendar date supplied on the command line."""
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ValueError("use YYYY-MM-DD format") from error


def subtract_months(value: date, months: int) -> date:
    """Subtract calendar months, clamping to the last valid day of the month."""
    if months <= 0:
        raise ValueError("months must be positive")
    month_index = value.year * 12 + value.month - 1 - months
    year, month_offset = divmod(month_index, 12)
    month = month_offset + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def get_date_range(months: int, end_date: date) -> tuple[date, date]:
    """Return the requested calendar-month interval ending on end_date."""
    if months <= 0:
        raise ValueError("months must be positive")
    if end_date > datetime.now(timezone.utc).date():
        raise ValueError("The end date cannot be in the future.")
    return subtract_months(end_date, months), end_date


class NetworkAccessDenied(RuntimeError):
    """The operating system or execution environment denied socket access."""


class MarketDataRateLimited(RuntimeError):
    """The service requested that clients stop sending requests for now."""


def is_network_permission_error(error: object) -> bool:
    """Recognize permission-denied socket errors on Windows and POSIX."""
    return isinstance(error, PermissionError) or (
        isinstance(error, OSError)
        and (error.errno in {errno.EACCES, errno.EPERM, 10013}
             or getattr(error, "winerror", None) == 10013)
    )


def fetch_json(url: str) -> dict:
    """Fetch a JSON response from a public market-data endpoint."""
    parsed = urlparse(url)
    candidates = [url]
    if parsed.netloc in {"query1.finance.yahoo.com", "query2.finance.yahoo.com"}:
        suffix = parsed.path
        if parsed.query:
            suffix += "?" + parsed.query
        candidates = [host + suffix for host in YAHOO_QUERY_HOSTS]

    last_error = None
    for candidate in candidates:
        request = Request(
            candidate,
            headers={"User-Agent": "Mozilla/5.0 (compatible; StockMarketWatcher/1.0)"},
        )
        for attempt in range(3):
            try:
                with urlopen(request, timeout=15) as response:
                    return json.load(response)
            except HTTPError as error:
                last_error = RuntimeError(f"Market data request failed (HTTP {error.code}).")
                if error.code == 429:
                    raise MarketDataRateLimited(
                        "Market data service rate limit reached (HTTP 429); "
                        "wait before retrying."
                    ) from error
                if error.code not in {500, 502, 503, 504}:
                    break
            except URLError as error:
                if is_network_permission_error(error.reason):
                    raise NetworkAccessDenied(
                        "Outbound network access was denied by the operating system "
                        "or execution environment (socket permission error). Check "
                        "the chat's network permissions, sandbox, firewall, or proxy "
                        f"configuration; then retry. Details: {error.reason}"
                    ) from error
                last_error = RuntimeError(
                    f"Could not reach the market data service: {error.reason}"
                )
            except OSError as error:
                if is_network_permission_error(error):
                    raise NetworkAccessDenied(
                        "Outbound network access was denied by the operating system "
                        "or execution environment (socket permission error). Check "
                        "the chat's network permissions, sandbox, firewall, or proxy "
                        f"configuration; then retry. Details: {error}"
                    ) from error
                last_error = RuntimeError(
                    f"Could not reach the market data service: {error}"
                )
            except json.JSONDecodeError as error:
                raise RuntimeError("The market data service returned invalid JSON.") from error
            if attempt < 2:
                retry_time.sleep(1 + attempt)
    raise last_error or RuntimeError("The market data service request failed.")


def fetch_stock_history(brand: str, start_date: date, end_date: date,
                        resolved: dict | None = None) -> dict:
    """Fetch daily closes from a fixture or Yahoo Finance."""
    resolved = resolved or resolve_equity(brand)
    ticker = resolved["ticker"]

    if FIXTURE_DATA is not None:
        entry = fixture_symbol(ticker)
        if not entry:
            raise ValueError(f"No fixture symbol was found for {ticker}.")
        quote = fixture_quote(entry, brand)
        if not quote["observations"]:
            raise ValueError(f"No historical closing prices are available for {ticker}.")
        quote["source_name"] = "fixture"
        quote["source_url"] = None
        quote["retrieved_at"] = datetime.now(timezone.utc).isoformat()
        quote.setdefault("exchange", entry.get("exchange") or "Unavailable")
        quote["corporate_actions_verified"] = True
        return quote
    
    # We learn the exchange timezone from the response. Pad the UTC request
    # so sessions on either boundary are not lost, then filter in exchange time.
    period1 = int(
        datetime.combine(start_date - timedelta(days=1), time.min, timezone.utc).timestamp()
    )
    period2 = int(
        datetime.combine(end_date + timedelta(days=2), time.min, timezone.utc).timestamp()
    )
    chart_url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?" + urlencode(
        {"period1": period1, "period2": period2, "interval": "1d", "events": "splits"}
    )
    chart_data = fetch_json(chart_url)
    chart = chart_data.get("chart", {})
    if chart.get("error"):
        raise ValueError(f"Could not retrieve a quote for {ticker}.")
    results = chart.get("result") or []
    if not results:
        raise ValueError(f"No latest quote is available for {ticker}.")

    metadata = results[0].get("meta", {})
    timestamps = results[0].get("timestamp") or []
    quote_data = results[0].get("indicators", {}).get("quote", [{}])[0]
    closes = quote_data.get("close", [])
    timezone_name = metadata.get("exchangeTimezoneName")
    if not timezone_name:
        raise ValueError(
            f"Yahoo Finance did not provide an exchange timezone for {ticker}."
        )
    try:
        exchange_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as error:
        raise ValueError(
            f"Yahoo Finance returned an unknown exchange timezone for {ticker}."
        ) from error
    currency = metadata.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        raise ValueError(
            f"Yahoo Finance did not provide a currency for {ticker}; refusing to compare incompatible prices."
        )

    regular_period = (
        metadata.get("currentTradingPeriod") or {}
    ).get("regular") or {}
    regular_start = regular_period.get("start")
    regular_end = regular_period.get("end")
    current_period_date = (
        datetime.fromtimestamp(regular_start, exchange_timezone).date()
        if isinstance(regular_start, (int, float))
        else datetime.now(exchange_timezone).date()
    )
    regular_session_open = (
        not isinstance(regular_end, (int, float))
        or datetime.now(timezone.utc)
        < datetime.fromtimestamp(regular_end, timezone.utc)
    )
    observations = []
    for timestamp, price in zip(timestamps, closes):
        if not isinstance(price, (int, float)):
            continue
        session_date = datetime.fromtimestamp(timestamp, exchange_timezone).date()
        if not start_date <= session_date <= end_date:
            continue
        if regular_session_open and session_date == current_period_date:
            continue
        observations.append(
            {
                "price": price,
                "observed_at": datetime.fromtimestamp(
                    timestamp, timezone.utc
                ).isoformat(),
                "exchange_session_date": session_date.isoformat(),
                "price_basis": "unadjusted",
            }
        )
    if not observations:
        raise ValueError(f"No historical closing prices are available for {ticker}.")

    return {
        "brand": brand,
        "ticker": ticker,
        "company": metadata.get("longName") or metadata.get("shortName") or brand,
        "currency": currency,
        "exchange": metadata.get("fullExchangeName") or metadata.get("exchange") or timezone_name,
        "price_hint": metadata.get("priceHint", 2),
        "price_basis": "unadjusted",
        "split_dates": [
            session_date.isoformat()
            for session_date in extract_split_dates(results[0], exchange_timezone)
            if start_date <= session_date <= end_date
        ],
        "observations": observations,
        "source_name": "yahoo finance",
        "source_url": chart_url,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "corporate_actions_verified": True,
    }


def extract_split_dates(chart_result: dict, exchange_timezone: ZoneInfo) -> list[date]:
    """Put split events on the same exchange-local date axis as daily closes."""
    events = chart_result.get("events") or {}
    splits = events.get("splits") or {}
    dates = []
    for value in splits.values() if isinstance(splits, dict) else []:
        timestamp = value.get("date") if isinstance(value, dict) else None
        if isinstance(timestamp, (int, float)):
            dates.append(datetime.fromtimestamp(timestamp, exchange_timezone).date())
    return sorted(set(dates))


def comparison_is_valid(quote: dict, first: dict, last: dict) -> bool:
    """Reject comparisons across split events for unadjusted closes."""
    if quote.get("price_basis") == "split-adjusted":
        return True
    start = date.fromisoformat(observation_session_date(first))
    end = date.fromisoformat(observation_session_date(last))
    return not any(
        start < date.fromisoformat(split_date) <= end
        for split_date in quote.get("split_dates", [])
    )


def comparison_is_valid_with_history(
    quote: dict, first: dict, last: dict, ticker: str, database_path: Path
) -> tuple[bool, bool]:
    """Reject comparisons across split events; verify coverage for full baseline→latest interval.
    
    Returns:
        (is_valid, coverage_verified): 
        - is_valid: True if no splits occurred strictly after the baseline and at or before the latest session
        - coverage_verified: True if the provider observations cover the baseline interval, or an in-window split establishes rebaseline
    """
    if quote.get("price_basis") == "split-adjusted":
        return (True, True)
    
    start = date.fromisoformat(observation_session_date(first))
    end = date.fromisoformat(observation_session_date(last))
    # Check splits in current fetch window
    split_dates_in_fetch = quote.get("split_dates", [])
    
    # Check splits recorded in database
    database_split_dates = []
    try:
        with closing(sqlite3.connect(database_path)) as connection:
            rows = connection.execute(
                """
                SELECT s.split_date
                FROM splits s
                JOIN companies c ON s.company_id = c.company_id
                WHERE c.ticker = ?
                ORDER BY s.split_date
                """,
                (ticker,),
            ).fetchall()
            database_split_dates = [row[0] for row in rows]
    except Exception:
        pass
    
    # Only splits strictly after the baseline and through the newest observation
    # invalidate a baseline comparison. Splits on or before the baseline are ignored.
    all_split_dates = list(set(split_dates_in_fetch + database_split_dates))
    parsed_split_dates = []
    for split_date in all_split_dates:
        try:
            parsed_split_dates.append(date.fromisoformat(split_date))
        except (TypeError, ValueError):
            continue
    split_dates_in_interval = [
        split_date
        for split_date in parsed_split_dates
        if start < split_date <= end
    ]
    is_valid = not bool(split_dates_in_interval)
    
    # Verify coverage independently. Partial provider observations do not prove
    # split-free history across the post-baseline interval.
    coverage_verified = True
    observations = sorted(quote.get("observations", []), key=observation_session_date)
    split_in_interval = bool(split_dates_in_interval)
    if not observations:
        coverage_verified = False
    if quote.get("corporate_actions_verified") is False and not split_in_interval:
        coverage_verified = False
    if observations:
        fetch_start = date.fromisoformat(observation_session_date(observations[0]))
        if fetch_start > start and not split_in_interval:
            coverage_verified = False
    
    return (is_valid, coverage_verified)


def significant_moves(quote: dict) -> list[dict]:
    """Return the largest daily close-to-close moves, up to a fixed limit."""
    observations = sorted(quote["observations"], key=observation_session_date)
    moves = []
    for previous, current in zip(observations, observations[1:]):
        if not previous["price"]:
            continue
        pair_quote = {
            "price_basis": quote.get("price_basis", "unadjusted"),
            "split_dates": quote.get("split_dates", []),
        }
        if not comparison_is_valid(pair_quote, previous, current):
            continue
        change = current["price"] - previous["price"]
        percent_change = change / previous["price"] * 100
        moves.append(
            {
                "previous": previous,
                "current": current,
                "change": change,
                "percent_change": percent_change,
            }
        )
    moves.sort(key=lambda move: abs(move["percent_change"]), reverse=True)
    return moves[:TOP_PRICE_CHANGE_COUNT]


def calculate_daily_volatility(quote: dict) -> float | None:
    """Return population standard deviation of close-to-close percentage returns."""
    observations = sorted(quote["observations"], key=observation_session_date)
    returns = []
    for previous, current in zip(observations, observations[1:]):
        if not previous["price"]:
            continue
        pair_quote = {
            "price_basis": quote.get("price_basis", "unadjusted"),
            "split_dates": quote.get("split_dates", []),
        }
        if not comparison_is_valid(pair_quote, previous, current):
            continue
        returns.append((current["price"] - previous["price"]) / previous["price"] * 100)
    if not returns:
        return None
    if len(returns) == 1:
        return 0.0
    return statistics.pstdev(returns)


def observation_session_date(observation: dict) -> str:
    """Return the exchange-local session date, with legacy quote compatibility."""
    if "exchange_session_date" in observation:
        return observation["exchange_session_date"]
    return datetime.fromisoformat(observation["observed_at"]).date().isoformat()


def quote_provenance(quote: dict) -> dict:
    """Return normalized provenance fields for quotes and reports."""
    observations = quote.get("observations") or []
    latest = observations[-1] if observations else None
    source_name = str(quote.get("source_name") or quote.get("source") or "Unavailable")
    source_url = quote.get("source_url")
    exchange = quote.get("exchange") or "Unavailable"
    currency = quote.get("currency")
    if not currency or str(currency).upper() == "UNKNOWN":
        currency = "Unavailable"
    retrieved_at = quote.get("retrieved_at") or "Unavailable"
    basis = quote.get("price_basis") or "unadjusted"
    latest_observed_at = latest.get("observed_at") if latest else "Unavailable"
    latest_session = observation_session_date(latest) if latest else "Unavailable"
    return {
        "source_name": source_name,
        "source_url": source_url,
        "exchange": exchange,
        "currency": currency,
        "retrieved_at": retrieved_at,
        "basis": basis,
        "latest_observed_at": latest_observed_at,
        "latest_session": latest_session,
    }


def data_freshness(quote: dict) -> str:
    """Flag unavailable or stale quote observations without guessing freshness."""
    observations = quote.get("observations") or []
    if not observations:
        return "Unavailable"
    latest_session = observation_session_date(sorted(
        observations, key=observation_session_date
    )[-1])
    try:
        latest_date = date.fromisoformat(latest_session)
    except (TypeError, ValueError):
        return "Unavailable"
    if latest_date < date.today() - timedelta(days=7):
        return f"Stale (latest exchange session: {latest_session})"
    return f"Fresh (latest exchange session: {latest_session})"


def parse_news_date(value: object) -> datetime | None:
    """Parse Yahoo's epoch or ISO publication timestamp into UTC."""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def normalize_news_item(item: dict) -> dict | None:
    """Normalize legacy and current Yahoo Finance news response shapes."""
    content = item.get("content")
    if not isinstance(content, dict):
        content = item
    title = content.get("title")
    if not isinstance(title, str) or not title.strip():
        return None

    url = content.get("link")
    if not isinstance(url, str):
        for key in ("canonicalUrl", "clickThroughUrl"):
            candidate = content.get(key)
            if isinstance(candidate, dict) and isinstance(candidate.get("url"), str):
                url = candidate["url"]
                break
    parsed_url = urlparse(url) if isinstance(url, str) else None
    if (
        parsed_url is None
        or parsed_url.scheme not in {"http", "https"}
        or not parsed_url.netloc
    ):
        return None

    published_at = parse_news_date(
        content.get("providerPublishTime") or content.get("pubDate")
    )
    if published_at is None:
        return None

    provider = content.get("provider")
    publisher = (
        provider.get("displayName")
        if isinstance(provider, dict)
        else content.get("publisher")
    )
    related_tickers = content.get("relatedTickers") or item.get("relatedTickers") or []
    if not isinstance(related_tickers, list):
        related_tickers = []
    symbols = set()
    for related in related_tickers:
        symbol = related.get("symbol") if isinstance(related, dict) else related
        if isinstance(symbol, str):
            symbols.add(symbol.upper())
    summary = (
        content.get("summary")
        or content.get("description")
        or content.get("synopsis")
    )
    return {
        "title": title.strip(),
        "url": url,
        "published_at": published_at.isoformat(),
        "publisher": publisher if isinstance(publisher, str) else "Yahoo Finance",
        "summary": summary if isinstance(summary, str) else None,
        "related_tickers": symbols,
    }


def fetch_related_news(
    ticker: str, move_date: date, company: str | None = None
) -> list[dict]:
    """Search Yahoo Finance news, or return no news in offline fixture mode."""
    if FIXTURE_DATA is not None:
        return []

    search_url = "https://query1.finance.yahoo.com/v1/finance/search?"
    candidates = []
    seen_urls = set()
    errors = []
    successful_queries = 0
    yahoo_queries = [f"{ticker} {move_date.isoformat()}", ticker]
    if company and company.strip().casefold() != ticker.casefold():
        yahoo_queries.extend([f"{company} {move_date.isoformat()}", company])
    # Date terms are best-effort keywords, not a server-side date filter.
    for offset in range(1, NEWS_DATE_WINDOW_DAYS + 1):
        for day_number in (move_date.toordinal() - offset, move_date.toordinal() + offset):
            if not date.min.toordinal() <= day_number <= date.max.toordinal():
                continue
            search_day = date.fromordinal(day_number).isoformat()
            yahoo_queries.append(f"{ticker} {search_day}")
            if company and company.strip().casefold() != ticker.casefold():
                yahoo_queries.append(f"{company} {search_day}")
    for query_index, query in enumerate(yahoo_queries):
        # Search by company too when ticker results have no article near the move.
        if query_index >= 2 and any(
            abs((datetime.fromisoformat(article["published_at"]).date() - move_date).days)
            <= NEWS_DATE_WINDOW_DAYS
            for article in candidates
        ):
            break
        url = search_url + urlencode(
            {"q": query, "quotesCount": 0, "newsCount": 25}
        )
        try:
            response = fetch_json(url)
        except (NetworkAccessDenied, MarketDataRateLimited):
            raise
        except RuntimeError as error:
            errors.append(f"Yahoo Finance: {error}")
            continue
        news_items = response.get("news", [])
        if not isinstance(news_items, list):
            errors.append("Yahoo Finance returned an invalid news response.")
            continue
        successful_queries += 1
        for item in news_items:
            if not isinstance(item, dict):
                continue
            article = normalize_news_item(item)
            if article is None:
                continue
            if (
                article["related_tickers"]
                and ticker.upper() not in article["related_tickers"]
            ):
                continue
            if article["url"] in seen_urls:
                continue
            seen_urls.add(article["url"])
            candidates.append(article)

    candidates.sort(
        key=lambda article: (
            ticker.upper() not in article["related_tickers"],
            abs(
                (
                    datetime.fromisoformat(article["published_at"]).date()
                    - move_date
                ).days
            ),
        )
    )

    def days_from_move(article: dict) -> int:
        return abs(
            (
                datetime.fromisoformat(article["published_at"]).date()
                - move_date
            ).days
        )

    in_window = [
        article
        for article in candidates
        if days_from_move(article) <= NEWS_DATE_WINDOW_DAYS
    ]
    if not in_window and errors:
        raise RuntimeError(
            ("Some news searches failed; no near-date news candidates were returned: "
             if successful_queries else "News searches failed: ")
            + "; ".join(dict.fromkeys(errors))
        )
    return in_window


def historical_news_queries(ticker: str, company: str, move_date: date) -> list[str]:
    """Provide date-bounded discovery queries for an agent's web search."""
    bounds = []
    start = move_date.toordinal() - NEWS_DATE_WINDOW_DAYS - 1
    end = move_date.toordinal() + NEWS_DATE_WINDOW_DAYS + 1
    if start >= date.min.toordinal():
        bounds.append(f"after:{date.fromordinal(start).isoformat()}")
    if end <= date.max.toordinal():
        bounds.append(f"before:{date.fromordinal(end).isoformat()}")
    terms = [ticker]
    if company.strip() and company.strip().casefold() != ticker.casefold():
        terms.append(company.strip())
    return [
        f'site:finance.yahoo.com "{term}" {" ".join(bounds)}'.strip()
        for term in terms
    ]


def store_snapshot(quote: dict, database_path: Path, source_name: str = "yahoo finance", source_url: str = None) -> int:
    """Append a quote to the database and return its snapshot ID.
    
    source_name: "yahoo finance" for live data or "fixture" for tutorial data
    source_url: URL to the endpoint for live data, or None for fixtures
    """
    captured_at = datetime.now(timezone.utc).isoformat()

    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            """
            INSERT INTO companies (name, ticker, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET name = excluded.name
            """,
            (quote["company"], quote["ticker"], captured_at),
        )
        company_id = connection.execute(
            "SELECT company_id FROM companies WHERE ticker = ?",
            (quote["ticker"],),
        ).fetchone()[0]
        session_date = observation_session_date(quote)
        existing = connection.execute(
            """
            SELECT snapshot_id FROM snapshots
            WHERE company_id = ? AND exchange_session_date = ?
              AND currency = ? AND price_basis = 'unadjusted'
            """,
            (company_id, session_date, quote["currency"]),
        ).fetchone()
        if existing:
            return existing[0]

        cursor = connection.execute(
            """
            INSERT INTO snapshots (
                company_id, captured_at, observed_at,
                exchange_session_date, price, currency, exchange, price_basis,
                source_name, source_url
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'unadjusted', ?, ?)
            """,
            (
                company_id,
                captured_at,
                quote["observed_at"],
                session_date,
                quote["price"],
                quote["currency"],
                quote.get("exchange") or "Unavailable",
                source_name,
                source_url,
            ),
        )
        return cursor.lastrowid


def store_news_item(
    article: dict, snapshot_id: int, database_path: Path
) -> None:
    """Append a Yahoo Finance news item linked to a snapshot."""
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            """
            INSERT INTO news_items (
                snapshot_id, published_at, title, url, summary
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                snapshot_id,
                article["published_at"],
                article["title"],
                article["url"],
                article["summary"],
            ),
        )


def store_splits(ticker: str, split_dates: list[str], database_path: Path) -> None:
    """Record historical split dates for a company."""
    if not split_dates:
        return
    
    captured_at = datetime.now(timezone.utc).isoformat()
    
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        company_id = connection.execute(
            "SELECT company_id FROM companies WHERE ticker = ?",
            (ticker,),
        ).fetchone()
        
        if not company_id:
            return
        
        company_id = company_id[0]
        
        for split_date in split_dates:
            connection.execute(
                """
                INSERT INTO splits (company_id, split_date, recorded_at)
                VALUES (?, ?, ?)
                ON CONFLICT(company_id, split_date) DO NOTHING
                """,
                (company_id, split_date, captured_at),
            )


def add_watched_symbol(quote: dict, confirmed_ticker: str, database_path: Path) -> dict:
    """Add an explicitly confirmed Yahoo Finance symbol to the watch registry."""
    resolved_ticker = str(quote["ticker"]).upper()
    confirmed_ticker = confirmed_ticker.strip().upper()
    if confirmed_ticker != resolved_ticker:
        raise ValueError(
            f"Confirmation mismatch: Yahoo Finance resolved {quote['brand']!r} "
            f"to {resolved_ticker}, not {confirmed_ticker}."
        )

    captured_at = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            """
            INSERT INTO companies (name, ticker, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET name = excluded.name
            """,
            (quote["company"], resolved_ticker, captured_at),
        )
        company_id = connection.execute(
            "SELECT company_id FROM companies WHERE ticker = ?", (resolved_ticker,)
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO watched_symbols (company_id, added_at, active) "
            "VALUES (?, ?, 1) "
            "ON CONFLICT(company_id) DO UPDATE SET "
            "active = 1",
            (company_id, captured_at),
        )
        row = connection.execute(
            """
            SELECT w.watch_id, c.ticker, w.added_at, w.active
            FROM watched_symbols w
            JOIN companies c ON c.company_id = w.company_id
            WHERE w.company_id = ?
            """,
            (company_id,),
        ).fetchone()
    return {
        "watch_id": row[0],
        "ticker": resolved_ticker,
        "added_at": row[2],
        "active": bool(row[3]),
        "company": quote["company"],
    }


def escape_markdown_text(value: str) -> str:
    """Escape untrusted text before including it in a Markdown report."""
    for character in ("\\", "`", "*", "_", "{", "}", "[", "]", "<", ">", "|"):
        value = value.replace(character, f"\\{character}")
    return value.replace("\n", " ").replace("\r", " ")


def write_error_report(report_dir: Path, brand: str, reason: str,
                       ticker: str | None = None,
                       baseline_unchanged: bool = False,
                       provenance: dict | None = None) -> Path:
    """Write a dated warning report for a brand whose fetch did not complete."""
    report_symbol = ticker or brand
    filename_symbol = re.sub(r"[^A-Za-z0-9.-]+", "_", report_symbol).strip("_.-")
    filename_symbol = filename_symbol.upper() or "UNKNOWN"
    report_date = datetime.now(timezone.utc).strftime("%Y%m%d")
    report_path = report_dir / f"{filename_symbol}_{report_date}_error.md"
    report_dir.mkdir(parents=True, exist_ok=True)
    provenance = provenance or {}
    source_name = provenance.get("source_name") or "Unavailable"
    source_url = provenance.get("source_url")
    exchange = provenance.get("exchange") or "Unavailable"
    currency = provenance.get("currency") or "Unavailable"
    retrieved_at = provenance.get("retrieved_at") or "Unavailable"
    basis = provenance.get("basis") or "Unavailable"
    lines = [
        f"# Stock check warning: {escape_markdown_text(brand)}",
        "",
        f"- Brand requested: {escape_markdown_text(brand)}",
        f"- Resolved ticker: {escape_markdown_text(ticker or 'Unavailable')}",
        f"- Exchange: {escape_markdown_text(str(exchange))}",
        f"- Currency: {escape_markdown_text(str(currency))}",
        f"- Price basis: {escape_markdown_text(str(basis))}",
        f"- Source: {escape_markdown_text(str(source_name))}" + (
            f" ({escape_markdown_text(str(source_url))})" if source_url else ""
        ),
        f"- Retrieval timestamp: {escape_markdown_text(str(retrieved_at))}",
        "- Data freshness: Unavailable",
    ]
    lines.extend([
        "- Status: This brand was not checked because the operation failed.",
        (
            "- Watch baseline: baseline_price and baseline_session_date were left untouched."
            if baseline_unchanged
            else "- Watch baseline: Not modified by this operation."
        ),
        f"- Reason: {escape_markdown_text(reason)}",
    ])
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def write_watch_check_report(report_dir: Path, ticker: str, company: str,
                             result: dict, threshold_percent: float,
                             currency: str, provenance: dict | None = None) -> Path:
    """Write a concise watch-check report for a successfully checked symbol."""
    filename_symbol = re.sub(r"[^A-Za-z0-9.-]+", "_", ticker).strip("_.-")
    filename_symbol = filename_symbol.upper() or "UNKNOWN"
    report_date = datetime.now(timezone.utc).strftime("%Y%m%d")
    report_path = report_dir / f"{filename_symbol}_{report_date}_watch-check.md"
    report_dir.mkdir(parents=True, exist_ok=True)
    provenance = provenance or {}
    source_name = provenance.get("source_name") or "Unavailable"
    source_url = provenance.get("source_url")
    exchange = provenance.get("exchange") or "Unavailable"
    observed_at = provenance.get("latest_observed_at") or "Unavailable"
    retrieved_at = provenance.get("retrieved_at") or "Unavailable"
    basis = provenance.get("basis") or "unadjusted"
    freshness = provenance.get("freshness") or "Unavailable"

    lines = [
        f"# Watch check: {escape_markdown_text(company)} ({escape_markdown_text(ticker)})",
        "",
        f"- Ticker: {escape_markdown_text(str(ticker))}",
        f"- Session: {result['new_session_date']}",
        f"- Latest close: {result['new_price']:,.2f} {currency}",
        f"- Threshold: {threshold_percent:.2f}%",
        f"- Exchange: {escape_markdown_text(str(exchange))}",
        f"- Currency: {escape_markdown_text(str(currency))}",
        f"- Price basis: {escape_markdown_text(str(basis))}",
        f"- Source: {escape_markdown_text(str(source_name))}" + (
            f" ({escape_markdown_text(str(source_url))})" if source_url else ""
        ),
        f"- Source name: {escape_markdown_text(str(source_name))}",
        f"- Source URL: {escape_markdown_text(str(source_url))}" if source_url else "- Source URL: Unavailable",
        f"- Quote/retrieval timestamp: {escape_markdown_text(str(retrieved_at))}",
        f"- Latest observation timestamp: {escape_markdown_text(str(observed_at))}",
        f"- Data freshness: {escape_markdown_text(str(freshness))}",
    ]

    if result["baseline_established"]:
        lines.extend([
            "- Status: Baseline established",
            "- Alert: no",
            "- Net change: N/A",
            "- Percentage change: N/A",
        ])
    elif result.get("same_session"):
        lines.extend([
            "- Status: Same session as the baseline",
            "- Alert: no",
            "- Net change: N/A",
            "- Percentage change: N/A",
        ])
    elif result.get("older_session"):
            lines.extend([
                "- Status: Older session than the baseline",
                "- Alert: no",
                "- Net change: N/A",
                "- Percentage change: N/A",
            ])
    elif result["percent_change"] is None:
        lines.extend([
            f"- Status: Comparison skipped ({result['reason']})",
            "- Alert: no",
            "- Net change: N/A",
            "- Percentage change: N/A",
        ])
    else:
        lines.extend([
            f"- Net change: {result['net_change']:+,.2f} {currency}",
            f"- Percentage change: {result['percent_change']:+.2f}%",
            f"- Alert: {'yes' if result['flag'] else 'no'}",
        ])

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def format_quote(quote: dict) -> str:
    """Format the period summary, skipping comparisons across splits."""
    precision = quote["price_hint"]
    if not isinstance(precision, int) or not 0 <= precision <= 8:
        precision = 2
    observations = sorted(quote["observations"], key=observation_session_date)
    first = observations[0]
    last = observations[-1]
    basis = quote.get("price_basis", "unadjusted")
    start_text = observation_session_date(first)
    end_text = observation_session_date(last)
    source = quote.get("source", "Yahoo Finance")
    currency = quote["currency"]
    daily_volatility = calculate_daily_volatility(quote)
    volatility_text = (
        f"; daily volatility {daily_volatility:.2f}%"
        if daily_volatility is not None
        else "; daily volatility N/A"
    )
    if not comparison_is_valid(quote, first, last):
        split_text = ", ".join(quote.get("split_dates", [])) or "a stock split"
        return (
            f"{quote['company']} ({quote['ticker']}): price comparison skipped "
            f"because the unadjusted series spans {split_text}; "
            f"period {start_text} to {end_text}; {len(observations)} daily closes "
            f"(price basis: {basis}; currency: {currency}; source: {source})"
        )
    net_change = last["price"] - first["price"]
    percent_change = net_change / first["price"] * 100 if first["price"] else None
    percent_text = (
        f"{percent_change:+.2f}%"
        if percent_change is not None
        else "percentage change N/A (starting close is zero)"
    )
    return (
        f"{quote['company']} ({quote['ticker']}): net change "
        f"{net_change:+,.{precision}f} {currency} ({percent_text}) "
        f"from {start_text} to {end_text}; {len(observations)} daily closing prices"
        f"{volatility_text} "
        f"(price basis: {basis}; source: {source})"
    )


def write_report(quote, report_dir, requested_start, requested_end,
                moves=None, news_by_move=None, news_errors=None):
    """Write a split-aware Markdown stock performance report."""
    observations = sorted(quote.get("observations") or [], key=observation_session_date)
    if not observations:
        raise ValueError("Cannot generate a stock report without observations.")
    if not isinstance(quote.get("currency"), str) or not quote["currency"].strip():
        raise ValueError("Cannot generate a stock report without a currency.")

    quote_basis = quote.get("price_basis", "unadjusted")
    incompatible_observation_bases = [
        observation.get("price_basis", "unadjusted")
        for observation in observations
        if observation.get("price_basis", "unadjusted") != quote_basis
    ]
    if incompatible_observation_bases:
        raise ValueError(
            "Cannot combine observations with incompatible price bases "
            f"{quote_basis!r} and {sorted(set(incompatible_observation_bases))!r}."
        )

    precision = quote["price_hint"]
    if not isinstance(precision, int) or not 0 <= precision <= 8:
        precision = 2
    observations = sorted(quote["observations"], key=observation_session_date)
    first = observations[0]
    last = observations[-1]
    basis = quote.get("price_basis", "unadjusted")
    comparable = comparison_is_valid(quote, first, last)
    net_change = last["price"] - first["price"] if comparable else None
    percent_change = net_change / first["price"] * 100 if comparable and net_change is not None and first["price"] else None
    split_dates = ", ".join(quote.get("split_dates", []))
    source_name = quote.get("source_name", "Yahoo Finance")
    source_url = quote.get("source_url")
    currency = quote["currency"]
    exchange = quote.get("exchange") or "Unavailable"
    retrieved_at = quote.get("retrieved_at") or "Unavailable"
    freshness = data_freshness(quote)
    daily_volatility = calculate_daily_volatility(quote)

    lines = [
        f"# {quote['company']} ({quote['ticker']}) stock performance",
        "",
        f"- Requested period: {requested_start.isoformat()} to {requested_end.isoformat()}",
        f"- Available data: {observation_session_date(first)} to {observation_session_date(last)}",
        f"- Ticker: {quote['ticker']}",
        f"- Exchange: {exchange}",
        f"- Price basis: {basis}",
        "- Price basis note: unadjusted means Yahoo Finance raw closes; split-adjusted means historical closes are aligned for splits.",
        f"- Currency: {currency}",
        f"- Quote/retrieval timestamp: {retrieved_at}",
        f"- Data freshness: {freshness}",
    ]
    
    if source_url:
        lines.append(f"- Source: [{source_name}]({source_url}) historical daily closing prices")
    else:
        lines.append(f"- Source: {source_name} data")
    
    lines.extend([
        "",
        "## Summary Metrics",
        "",
        f"- Starting close ({observation_session_date(first)}): {first['price']:,.{precision}f} {currency}",
        f"- Ending close ({observation_session_date(last)}): {last['price']:,.{precision}f} {currency}",
    ])
    if comparable:
        lines.extend([
            f"- Net change: {net_change:+,.{precision}f} {currency}",
            (
                f"- Percentage change: {percent_change:+.2f}%"
                if percent_change is not None
                else "- Percentage change: N/A (starting close is zero)"
            ),
            (
                f"- Daily volatility: {daily_volatility:.2f}%"
                if daily_volatility is not None
                else "- Daily volatility: N/A"
            ),
        ])
    else:
        lines.extend([
            "- Net change: N/A - comparison skipped across a stock split",
            "- Percentage change: N/A - not comparable across a stock split",
            "- Daily volatility: N/A",
            f"- Split date(s): {split_dates}",
        ])

    moves = moves if moves is not None else significant_moves(quote)
    news_by_move = news_by_move or {}
    news_errors = news_errors or {}
    lines.extend(["", f"## Top {len(moves)} Daily Price Changes", ""])
    for move in moves:
        move_date = observation_session_date(move["current"])
        lines.extend([
            f"### {move_date}: {move['percent_change']:+.2f}%",
            "",
            f"- Close-to-close change: {move['change']:+,.{precision}f} {currency}",
        ])
        if move_date in news_errors:
            lines.append(f"- Related news lookup failed: {news_errors[move_date]}")
        elif not news_by_move.get(move_date):
            lines.append("- No near-date news candidate was returned by Yahoo Finance; "
                         "historical search coverage may be incomplete.")
        if move_date in news_errors or not news_by_move.get(move_date):
            for query in historical_news_queries(
                quote["ticker"], quote["company"], date.fromisoformat(move_date)
            ):
                lines.append(f"- Historical discovery query: `{query}`")
        for article in news_by_move.get(move_date, []):
            store = datetime.fromisoformat(article["published_at"]).strftime("%Y-%m-%d")
            lines.append(f"- [{article['title']}]({article['url']}) - {article['publisher']}, {store}")
            if article.get("summary"):
                lines.append(f"  - {article['summary']}")
            else:
                lines.append("  - Summary: Not provided by Yahoo Finance; article details need verification.")
            move_day = date.fromisoformat(move_date)
            article_day = datetime.fromisoformat(article["published_at"]).date()
            day_offset = (article_day - move_day).days
            timing = (
                "on the move date" if day_offset == 0
                else f"{abs(day_offset)} day(s) {'after' if day_offset > 0 else 'before'} the move"
            )
            association = (
                f"Yahoo tags this article to {quote['ticker']}"
                if quote["ticker"].upper() in article["related_tickers"]
                else f"Yahoo Finance returned this article for a {quote['ticker']} news search"
            )
            if abs(day_offset) > NEWS_DATE_WINDOW_DAYS:
                association = (f"outside the preferred three-day window; "
                               f"relevance to this move is unverified; {association}")
            lines.append(
                f"  - Unverified candidate: {association}; it was published {timing}. "
                "The timing/topic offer potential context, not proof that the article caused the price move."
            )
        lines.append("")

    lines.extend([
        "",
        "## Daily Closing Prices",
        "",
        f"| Date | Close ({currency}) | Observed at (UTC) | Source |",
        "| --- | ---: | --- | --- |",
    ])
    for observation in observations:
        observed_at = observation.get("observed_at") or "Unavailable"
        source_cell = (
            f"[{source_name}]({source_url})"
            if source_url
            else source_name
        )
        lines.append(
            f"| {observation_session_date(observation)} | "
            f"{observation['price']:,.{precision}f} | "
            f"{observed_at} | {source_cell} |"
        )

    report_dir.mkdir(parents=True, exist_ok=True)
    filename_symbol = re.sub(r"[^A-Za-z0-9.-]+", "_", str(quote["ticker"])).strip("_.-")
    filename_symbol = filename_symbol.upper() or "UNKNOWN"
    report_path = report_dir / f"{filename_symbol}_{datetime.now(timezone.utc).strftime('%Y%m%d')}.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def format_equity_candidates(candidates: list) -> None:
    """Print a list of equity candidates for user selection."""
    print("\nMultiple matches found for this search term. Which company did you mean?", file=sys.stderr)
    for i, candidate in enumerate(candidates, 1):
        company = (
            candidate.get("longname")
            or candidate.get("shortname")
            or candidate.get("longName")
            or candidate.get("shortName")
            or "Unknown"
        )
        ticker = candidate.get("symbol", "?").upper()
        print(f"  {i}. {company} ({ticker})", file=sys.stderr)
    print(
        "\nRetry with: --confirmed-ticker TICKER (e.g., --confirmed-ticker AAPL)",
        file=sys.stderr,
    )


def validate_ticker_in_candidates(confirmed_ticker: str, candidates: list) -> dict:
    """Validate that the confirmed ticker exists in the candidates and return it."""
    confirmed_ticker = confirmed_ticker.strip().upper()
    for candidate in candidates:
        if str(candidate.get("symbol", "")).upper() == confirmed_ticker:
            return candidate
    # Ticker not in candidates - raise error
    tickers = [str(c.get("symbol", "")).upper() for c in candidates]
    raise ValueError(
        f"Confirmed ticker {confirmed_ticker!r} not found in candidates: {', '.join(tickers)}"
    )


def resolve_equity(brand: str, confirmed_ticker: str = None) -> dict:
    """Resolve a brand or ticker through a fixture or Yahoo Finance.
    
    If multiple equity matches are found and confirmed_ticker is None, raises MultipleMatches.
    If confirmed_ticker is provided, validates and returns the matching candidate.
    """

    if FIXTURE_DATA is not None:
        entry = fixture_symbol(brand)
        if not entry:
            raise ValueError(f"No fixture symbol was found for {brand!r}.")
        ticker = str(entry.get("ticker") or brand).upper()
        return {
            "brand": brand,
            "ticker": ticker,
            "company": entry.get("company") or entry.get("brand") or brand,
        }

    search_url = "https://query1.finance.yahoo.com/v1/finance/search?" + urlencode(
        {"q": brand, "quotesCount": 10, "newsCount": 0}
    )
    search_data = fetch_json(search_url)
    quotes = search_data.get("quotes", [])
    equity_matches = [
        quote
        for quote in quotes
        if isinstance(quote, dict) and quote.get("quoteType") == "EQUITY" and quote.get("symbol")
    ]
    if not equity_matches:
        raise ValueError(f"No publicly traded stock was found for {brand!r}.")

    # If confirmed_ticker is provided first, validate and use it
    if confirmed_ticker:
        match = validate_ticker_in_candidates(confirmed_ticker, equity_matches)
        ticker = str(match["symbol"]).strip().upper()
        company = (
            match.get("longname")
            or match.get("shortname")
            or match.get("longName")
            or match.get("shortName")
            or brand
        )
        return {"brand": brand, "ticker": ticker, "company": company}

    # Try exact match first (when no confirmation provided)
    exact_match = next(
        (quote for quote in equity_matches
         if str(quote["symbol"]).upper() == brand.strip().upper()),
        None,
    )
    
    # If we have an exact match, use it; if multiple candidates and no exact match, raise exception
    if exact_match:
        match = exact_match
    elif len(equity_matches) > 1:
        # Multiple candidates exist - require confirmation
        raise MultipleMatches(brand, equity_matches)
    else:
        # Single candidate with no exact match - use it
        match = equity_matches[0]

    ticker = str(match["symbol"]).strip().upper()
    company = (
        match.get("longname")
        or match.get("shortname")
        or match.get("longName")
        or match.get("shortName")
        or brand
    )
    return {"brand": brand, "ticker": ticker, "company": company}


def check_watched_symbol(resolved: dict, threshold_percent: float, database_path: Path) -> dict:
    """Check a watched symbol and establish or update its session baseline."""
    ticker = str(resolved["ticker"]).upper()
    with closing(sqlite3.connect(database_path)) as connection:
        row = connection.execute(
            """
            SELECT w.baseline_price, w.baseline_session_date
            FROM watched_symbols w
            JOIN companies c ON c.company_id = w.company_id
            WHERE c.ticker = ? AND w.active = 1
            """,
            (ticker,),
        ).fetchone()
    if row is None:
        raise ValueError(f"{ticker} is not in the active watchlist.")

    baseline_price, baseline_session_date = row
    today = date.today()
    
    # Determine fetch span: if baseline is >31 days old, extend fetch to cover baseline→today
    if baseline_session_date:
        try:
            baseline_session_date_obj = date.fromisoformat(baseline_session_date)
            days_since_baseline = (today - baseline_session_date_obj).days
            if days_since_baseline > 31:
                fetch_start = baseline_session_date_obj
            else:
                fetch_start = today - timedelta(days=31)
        except (ValueError, TypeError):
            # Invalid baseline_session_date format; fall back to 31-day window
            fetch_start = today - timedelta(days=31)
    else:
        fetch_start = today - timedelta(days=31)

    quote = fetch_stock_history(
        ticker,
        fetch_start,
        today,
        resolved=resolved,
    )

    observations = sorted(quote["observations"], key=observation_session_date)
    latest = observations[-1]
    new_price = latest["price"]
    new_session_date = observation_session_date(latest)
    provenance = quote_provenance(quote)
    provenance["freshness"] = data_freshness(quote)
    # baseline_price and baseline_session_date already retrieved at top of function

    # Store observed data and split records only for a first baseline or a newer session.
    if baseline_price is None or baseline_session_date is None:
        store_splits(ticker, quote.get("split_dates", []), database_path)
        latest_snapshot_stored = store_snapshot(
            {**quote, **latest}, database_path,
            source_name=quote.get("source_name", "yahoo finance"),
            source_url=quote.get("source_url")
        )
        with closing(sqlite3.connect(database_path)) as connection, connection:
            connection.execute(
                """
                UPDATE watched_symbols
                SET baseline_price = ?, baseline_session_date = ?
                WHERE company_id = (
                    SELECT company_id FROM companies WHERE ticker = ?
                )
                """,
                (new_price, new_session_date, ticker),
            )
        return {
            "baseline_established": True,
            "flag": False,
            "new_price": new_price,
            "new_session_date": new_session_date,
            "net_change": 0.0,
            "percent_change": 0.0,
            "threshold_percent": threshold_percent,
            "latest_snapshot_id": latest_snapshot_stored,
            "currency": quote["currency"],
            "provenance": provenance,
        }

    if baseline_session_date is not None and new_session_date == baseline_session_date:
        return {
            "baseline_established": False,
            "same_session": True,
            "flag": False,
            "new_price": new_price,
            "new_session_date": new_session_date,
            "net_change": None,
            "percent_change": None,
            "threshold_percent": threshold_percent,
            "currency": quote["currency"],
            "provenance": provenance,
        }

    if baseline_session_date is not None and new_session_date < baseline_session_date:
        return {
            "baseline_established": False,
            "older_session": True,
            "flag": False,
            "new_price": new_price,
            "new_session_date": new_session_date,
            "net_change": None,
            "percent_change": None,
            "threshold_percent": threshold_percent,
            "currency": quote["currency"],
            "reason": "older exchange session than current baseline",
            "provenance": provenance,
        }

    # Only a strictly newer exchange session may advance the baseline or be written
    # as a market snapshot. Store splits and snapshots only after this guard.
    store_splits(ticker, quote.get("split_dates", []), database_path)
    latest_snapshot_stored = store_snapshot(
        {**quote, **latest}, database_path,
        source_name=quote.get("source_name", "yahoo finance"),
        source_url=quote.get("source_url")
    )

    pair = {
        "price_basis": quote.get("price_basis", "unadjusted"),
        "split_dates": quote.get("split_dates", []),
    }
    baseline = {
        "price": baseline_price,
        "exchange_session_date": baseline_session_date,
    }
    
    # Check if comparison is valid using both current and historical splits
    is_valid, coverage_verified = comparison_is_valid_with_history(quote, baseline, latest, ticker, database_path)
    if baseline_price == 0:
        coverage_verified = True
    
    if not coverage_verified:
        # Cannot verify split history for full baseline→latest interval: skip comparison
        return {
            "baseline_established": False,
            "flag": False,
            "coverage_error": True,
            "new_price": new_price,
            "new_session_date": new_session_date,
            "net_change": None,
            "percent_change": None,
            "threshold_percent": threshold_percent,
            "latest_snapshot_id": latest_snapshot_stored,
            "currency": quote["currency"],
            "reason": (
                f"Cannot verify stock split history for interval {baseline_session_date}..{new_session_date}. "
                f"Comparison skipped to avoid false alert due to potential undetected splits."
            ),
            "provenance": provenance,
        }

    if not is_valid:
        # Split detected: rebaseline silently without triggering an alert
        with closing(sqlite3.connect(database_path)) as connection, connection:
            connection.execute(
                """
                UPDATE watched_symbols
                SET baseline_price = ?, baseline_session_date = ?
                WHERE company_id = (
                    SELECT company_id FROM companies WHERE ticker = ?
                )
                """,
                (new_price, new_session_date, ticker),
            )
        return {
            "baseline_established": False,
            "flag": False,
            "new_price": new_price,
            "new_session_date": new_session_date,
            "net_change": None,
            "percent_change": None,
            "threshold_percent": threshold_percent,
            "latest_snapshot_id": latest_snapshot_stored,
            "currency": quote["currency"],
            "reason": "baseline reestablished after stock split",
            "provenance": provenance,
        }

    net_change = new_price - baseline_price
    percent_change = net_change / baseline_price * 100 if baseline_price else None
    comparison_reason = (
        "percentage change is undefined because the baseline close is zero"
        if percent_change is None
        else None
    )
    triggered = (
        percent_change is not None
        and (percent_change > threshold_percent or percent_change < -threshold_percent)
    )

    if new_session_date != baseline_session_date:
        with closing(sqlite3.connect(database_path)) as connection, connection:
            connection.execute(
                """
                UPDATE watched_symbols
                SET baseline_price = ?, baseline_session_date = ?
                WHERE company_id = (
                    SELECT company_id FROM companies WHERE ticker = ?
                )
                """,
                (new_price, new_session_date, ticker),
            )

    return {
        "baseline_established": False,
        "flag": triggered,
        "new_price": new_price,
        "new_session_date": new_session_date,
        "net_change": net_change,
        "percent_change": percent_change,
        "reason": comparison_reason,
        "threshold_percent": threshold_percent,
        "latest_snapshot_id": latest_snapshot_stored,
        "currency": quote["currency"],
        "provenance": provenance,
    }


def summarize_brand(brand: str, start_date: date, end_date: date,
                    database_path: Path, resolved: dict, reports_dir: Path | None = None) -> None:
    """Fetch, save, and report one brand without coupling it to other brands."""
    if reports_dir is None:
        reports_dir = Path.cwd() / REPORTS_DIR_NAME
    quote = fetch_stock_history(brand, start_date, end_date, resolved=resolved)
    snapshot_ids = {}
    for observation in quote["observations"]:
        snapshot_ids[observation["observed_at"]] = store_snapshot(
            {**quote, **observation}, database_path,
            source_name=quote.get("source_name", "yahoo finance"),
            source_url=quote.get("source_url")
        )
    moves = significant_moves(quote)
    news_by_move = {}
    news_errors = {}
    for move in moves:
        move_date = date.fromisoformat(observation_session_date(move["current"]))
        move_date_text = move_date.isoformat()
        try:
            articles = fetch_related_news(quote["ticker"], move_date, quote["company"])
        except (NetworkAccessDenied, MarketDataRateLimited) as error:
            for remaining in moves:
                remaining_date = observation_session_date(remaining["current"])
                if remaining_date not in news_by_move:
                    news_errors[remaining_date] = str(error)
            print(f"Warning: related news lookup failed: {error}", file=sys.stderr)
            break
        except RuntimeError as error:
            news_errors[move_date_text] = str(error)
            print(
                f"Warning: related news lookup failed for {quote['ticker']} "
                f"on {move_date_text}: {error}",
                file=sys.stderr,
            )
            continue
        news_by_move[move_date_text] = articles
        snapshot_id = snapshot_ids[move["current"]["observed_at"]]
        for article in articles:
            store_news_item(article, snapshot_id, database_path)
    report_path = write_report(
        quote,
        reports_dir,
        start_date,
        end_date,
        moves,
        news_by_move,
        news_errors,
    )
    print(format_quote(quote))
    for line in format_move_news(quote, moves, news_by_move, news_errors):
        print(line)
    print(f"Report: {format_runtime_path(report_path)}")


FIXTURE_DATA = None


def load_fixture(path: str | None) -> dict | None:
    """Load and validate a local offline fixture; live Yahoo access remains the default."""
    if not path:
        return None
    fixture_path = Path(path)
    if not fixture_path.is_file():
        raise ValueError(f"Fixture file was not found: {fixture_path}")
    try:
        fixture_text = fixture_path.read_text(encoding="utf-8")
        fixture = json.loads(fixture_text)
    except json.JSONDecodeError as error:
        raise ValueError(f"Fixture file contains invalid JSON: {fixture_path}") from error
    except OSError as error:
        raise OSError(f"Could not read fixture file: {fixture_path}: {error}") from error
    if not isinstance(fixture, dict) or not isinstance(fixture.get("symbols"), dict):
        raise ValueError("Fixture must contain a 'symbols' JSON object.")
    return fixture


def fixture_symbol(brand: str) -> dict:
    """Find a fixture entry by ticker or configured brand name."""
    if FIXTURE_DATA is None:
        return {}
    needle = brand.strip().upper()
    for symbol_key, entry in FIXTURE_DATA["symbols"].items():
        if not isinstance(entry, dict):
            continue
        configured_ticker = str(entry.get("ticker") or symbol_key).upper()
        configured_brand = str(entry.get("brand") or "").upper()
        if needle in {symbol_key.upper(), configured_ticker, configured_brand}:
            return entry
    return {}


def fixture_quote(entry: dict, brand: str) -> dict:
    """Convert a fixture symbol entry to the normal resolved quote shape."""
    if entry.get("error"):
        raise ValueError(str(entry["error"]))
    observations = entry.get("observations")
    if not isinstance(observations, list) or not observations:
        raise ValueError(f"Fixture has no observations for {entry.get('ticker') or brand}.")
    normalized = []
    for observation in observations:
        if not isinstance(observation, dict):
            raise ValueError("Fixture observations must be JSON objects.")
        session_date = observation.get("session_date")
        price = observation.get("price")
        if not isinstance(session_date, str) or not isinstance(price, (int, float)):
            raise ValueError("Fixture observations require session_date and numeric price.")
        try:
            date.fromisoformat(session_date)
        except ValueError as error:
            raise ValueError(f"Fixture has an invalid session_date: {session_date}") from error
        normalized.append({
            "price": float(price),
            "observed_at": f"{session_date}T20:00:00+00:00",
            "exchange_session_date": session_date,
            "price_basis": "unadjusted",
        })
    ticker = str(entry.get("ticker") or brand).upper()
    currency = entry.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        raise ValueError(
            f"Fixture did not provide a currency for {ticker}; refusing to compare incompatible prices."
        )
    return {
        "brand": brand,
        "ticker": ticker,
        "company": entry.get("company") or entry.get("brand") or brand,
        "currency": currency,
        "exchange": entry.get("exchange") or "Unavailable",
        "price_hint": 2,
        "price_basis": "unadjusted",
        "split_dates": entry.get("split_dates", []) if isinstance(entry.get("split_dates", []), list) else [],
        "observations": normalized,
        "source": "Local fixture",
        "source_name": "fixture",
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
    }

def format_runtime_path(path: Path) -> str:
    """Return a concise working-directory-relative path when possible."""
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def main() -> int:
    """Parse the requested command and execute its action."""
    args = build_parser().parse_args()

    global FIXTURE_DATA
    try:
        FIXTURE_DATA = load_fixture(getattr(args, "fixture", None))
    except (ValueError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    fixture_mode = FIXTURE_DATA is not None

    if args.command == "init":
        try:
            database_path = initialize_project(fixture_mode=fixture_mode)
        except (OSError, sqlite3.Error) as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1
        state_dir = STATE_DIR_FIXTURE if fixture_mode else STATE_DIR_NAME
        reports_dir = REPORTS_DIR_FIXTURE if fixture_mode else REPORTS_DIR_NAME
        print(f"Initialized {state_dir}/ at {Path.cwd() / state_dir}")
        print(f"Initialized {reports_dir}/ at {Path.cwd() / reports_dir}")
        print(f"Initialized SQLite database at {database_path}")
        if fixture_mode:
            print("(Fixture mode: data isolated from live market data)")
        return 0

    if args.command in {"price", "summarize"}:
        try:
            database_path = initialize_project(fixture_mode=fixture_mode)
            start_date, end_date = get_date_range(args.months, args.fromdate)
        except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1
        had_errors = False
        confirmed_ticker = getattr(args, "confirmed_ticker", None)
        reports_dir = REPORTS_DIR_FIXTURE if fixture_mode else REPORTS_DIR_NAME
        for brand in args.brand:
            resolved = None
            try:
                resolved = resolve_equity(brand, confirmed_ticker)
                summarize_brand(
                    brand, start_date, end_date, database_path, resolved,
                    reports_dir=Path.cwd() / reports_dir
                )
            except MultipleMatches as multi_error:
                # Show candidates and ask user to confirm
                format_equity_candidates(multi_error.candidates)
                had_errors = True
            except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
                had_errors = True
                failed_ticker = resolved["ticker"] if resolved else None
                try:
                    error_report = write_error_report(
                        Path.cwd() / reports_dir,
                        brand,
                        str(error),
                        failed_ticker,
                    )
                    report_note = (
                        f" Error report: {format_runtime_path(error_report)}"
                    )
                except (OSError, ValueError) as report_error:
                    report_note = f" Could not write error report: {report_error}"
                print(
                    f"Warning: {brand} was not checked because its fetch failed: "
                    f"{error}.{report_note}",
                    file=sys.stderr,
                )
        return 1 if had_errors else 0

    if args.command == "watch":
        try:
            database_path = initialize_project(fixture_mode=fixture_mode)
            confirmed_ticker = getattr(args, "confirmed_ticker", None)
            resolved = resolve_equity(args.brand, confirmed_ticker)
            watched = add_watched_symbol(
                resolved, confirmed_ticker, database_path
            )
            print(
                f"Watching {watched['company']} ({watched['ticker']}); "
                f"Yahoo Finance confirmed the symbol."
            )
        except MultipleMatches as multi_error:
            # Show candidates and ask user to confirm
            format_equity_candidates(multi_error.candidates)
            return 1
        except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1
        return 0

    if args.command == "watch-check":
        try:
            database_path = initialize_project(fixture_mode=fixture_mode)
        except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1

        reports_dir = REPORTS_DIR_FIXTURE if fixture_mode else REPORTS_DIR_NAME
        had_errors = False
        for brand in args.brand:
            resolved = None
            try:
                resolved = resolve_equity(brand)
                result = check_watched_symbol(
                    resolved, args.threshold_percent, database_path
                )
            except MultipleMatches as multi_error:
                # Show candidates and ask user to confirm
                had_errors = True
                format_equity_candidates(multi_error.candidates)
                continue
            except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
                had_errors = True
                ticker = resolved["ticker"] if resolved else None
                try:
                    error_report = write_error_report(
                        Path.cwd() / reports_dir,
                        brand,
                        str(error),
                        ticker,
                        baseline_unchanged=True,
                    )
                    report_note = (
                        f" Error report: {format_runtime_path(error_report)}"
                    )
                except (OSError, ValueError) as report_error:
                    report_note = f" Could not write error report: {report_error}"
                symbol = f" ({ticker})" if ticker else ""
                print(
                    f"Warning: {brand}{symbol} was not checked: {error}. "
                    f"Its baseline fields were left untouched.{report_note}",
                    file=sys.stderr,
                )
                continue

            if result["baseline_established"]:
                print(
                    f"Baseline established for {resolved['ticker']} at "
                    f"{result['new_price']:.2f} on {result['new_session_date']}; "
                    "no alert on the first check."
                )
            elif result.get("same_session"):
                print(
                    f"No changes for {resolved['ticker']}: "
                    f"session {result['new_session_date']} matches the baseline session."
                )
            elif result.get("older_session"):
                print(
                    f"Skipped for {resolved['ticker']}: "
                    f"session {result['new_session_date']} is older than the baseline session."
                )
            elif result["percent_change"] is None:
                print(
                    f"Comparison skipped for {resolved['ticker']}: "
                    f"{result['reason']}."
                )
            else:
                sign = "+" if result["net_change"] >= 0 else "-"
                print(
                    f"{resolved['ticker']} net change: {sign}{abs(result['net_change']):.2f}; "
                    f"percent change: {sign}{abs(result['percent_change']):.2f}%; "
                    f"threshold: {result['threshold_percent']:.2f}%; "
                    f"session: {result['new_session_date']}; "
                    f"flag: {'yes' if result['flag'] else 'no'}"
                )

            report_path = write_watch_check_report(
                Path.cwd() / reports_dir,
                resolved["ticker"],
                resolved["company"],
                result,
                args.threshold_percent,
                result["currency"],
                result.get("provenance"),
            )
            print(f"Report: {format_runtime_path(report_path)}")
        return 1 if had_errors else 0

    return 2


def format_move_news(quote, moves, news_by_move, news_errors):
    """Format significant moves and related news for CLI output."""
    lines = []
    for move in moves:
        move_date = date.fromisoformat(observation_session_date(move["current"]))
        lines.append(
            f"Significant move on {move_date.isoformat()}: "
            f"{move['percent_change']:+.2f}% "
            f"({move['change']:+,.2f} {quote['currency']})."
        )
        if move_date.isoformat() in news_errors:
            lines.append(
                f"  Related news lookup failed: "
                f"{news_errors[move_date.isoformat()]}"
            )
        else:
            articles = news_by_move.get(move_date.isoformat(), [])
            if not articles:
                lines.append("  No near-date news candidate was returned by Yahoo Finance; "
                             "historical search coverage may be incomplete.")
            for article in articles:
                published_date = datetime.fromisoformat(article["published_at"]).date()
                lines.append(
                    f"  News: {article['title']} "
                    f"({article['publisher']}, {published_date.isoformat()})"
                )
                lines.append(f"  URL: {article['url']}")
                if article.get("summary"):
                    lines.append(f"  Summary: {article['summary']}")
                else:
                    lines.append("  Summary: Not provided by Yahoo Finance; article details need verification.")
                offset = (published_date - move_date).days
                timing = (
                    "on the move date" if offset == 0
                    else f"{abs(offset)} day(s) {'after' if offset > 0 else 'before'} the move"
                )
                association = (
                    f"Yahoo tags it to {quote['ticker']}"
                    if quote["ticker"].upper() in article["related_tickers"]
                    else f"Yahoo Finance returned it for a {quote['ticker']} news search"
                )
                if abs(offset) > NEWS_DATE_WINDOW_DAYS:
                    association = (f"outside the preferred three-day window; "
                                   f"relevance to this move is unverified; {association}")
                lines.append(
                    f"  Unverified candidate: {association}; it was published {timing}."
                )
        if (move_date.isoformat() in news_errors
                or not news_by_move.get(move_date.isoformat())):
            for query in historical_news_queries(
                quote["ticker"], quote["company"], move_date
            ):
                lines.append(f"  Historical discovery query: {query}")
    return lines


if __name__ == "__main__":
    raise SystemExit(main())

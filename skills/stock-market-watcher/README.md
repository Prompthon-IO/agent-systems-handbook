# Stock Market Watcher

This skill handles explicit requests about a named company's public stock price or performance. It identifies the requested company or ticker, records timestamped stock snapshots in the database, and can create a concise Markdown report. A company or brand mention by itself does not activate the skill.

## Why this Skill Exists

This skill combines historical price retrieval, local persistence, watchlist checks, and reports in a repeatable workflow. It is intended for students learning about skills and people interested in tracking stock prices.

## Key Features

- Resolves company names to tickers and fetches historical daily closes from Yahoo Finance.
- Stores snapshots locally, calculates price changes and volatility, and produces Markdown reports.
- Searches for news related to significant moves and supports explicit watchlist checks.

### Fetch and store a price snapshot

Fetch and store daily closing prices for the last calendar month:

```bash
python3 scripts/stock_watcher.py price --brand "Microsoft"
```

The command stores completed regular-session closes with session dates and capture times, prints price changes, searches for near-date news candidates, and writes a dated report. Prices are historical closes, not live or after-hours quotes.

The CLI discovers candidate news items and includes their source-provided snippets in the report. When invoked through Codex, the agent can open each article, verify its content, and add substantive two-paragraph summaries under the relevant moves for the user. See [price-source details](references/yahoo-finance-prices.md) and [news-source details](references/yahoo-finance-news.md).

### Price data source, retrieval, and coverage

Yahoo Finance is the sole price source. Prices retain the source currency; no currency conversion is performed. To choose a lookback and end date:

```bash
python3 scripts/stock_watcher.py price --brand "Microsoft" --months 6 --fromdate 2025-11-16
```

`--fromdate` defaults to today; `--months` defaults to `1` and must be positive. Net change uses the first and last available closes. Daily volatility is the population standard deviation of close-to-close percentage returns, not an annualized figure.

## End-to-End Workflows

1. Identify the requested company and date range, then resolve its ticker.
2. Retrieve and store daily closes, calculate trends, and identify the largest daily moves.
3. Find relevant Yahoo Finance news and write a report with sources and limitations.

## Summarize versus watch

Use `summarize` for a requested historical summary or stock-performance question:

```bash
python3 scripts/stock_watcher.py summarize --brand "Apple" --months 1
python3 scripts/stock_watcher.py summarize --brand "Apple" --brand "Microsoft"
```

Pass `--brand` once per company. Failures get separate `reports/[ticker]_[YYYYMMDD]_error.md` reports; other brands continue. Summaries save snapshots and news but do not add watch entries. `price` is a backward-compatible alias.

Use `watch` only for an explicit tracking request. Confirm the ticker resolved through Yahoo Finance before adding it:

```bash
python3 scripts/stock_watcher.py watch --brand "Apple" --confirmed-ticker "AAPL"
```

Watch mode validates the confirmed ticker and updates only the watch registry; it does not fetch price history or news.

### Check a watchlist baseline

```bash
python3 scripts/stock_watcher.py watch-check --brand "Apple"
python3 scripts/stock_watcher.py watch-check --brand "Apple" --threshold-percent 5
python3 scripts/stock_watcher.py watch-check --brand "Apple" --brand "MSFT"
```

A first successful check establishes a baseline without an alert. Later checks flag changes strictly greater than the threshold (3% by default) and update the baseline for a new comparable session. A failed fetch leaves that symbol's baseline unchanged, writes an error report, and does not prevent other brands from being checked.

### Offline fixture walkthrough

Use [`fixtures/watchlist_cases.json`](fixtures/watchlist_cases.json) for deterministic, offline examples. Its prices are in USD. Run this from the repository root:

```bash
python scripts/stock_watcher.py summarize --brand "TREND" --fixture fixtures/watchlist_cases.json
```

This writes a dated trend report without contacting Yahoo Finance. Fixture mode also supports `price`, `watch`, and `watch-check`. Use a separate working directory and an absolute script and fixture path if you do not want example data mixed with existing state.

From the repository root with a fresh state, register the fixture ticker and check it twice:

```bash
python scripts/stock_watcher.py watch --brand "AAPL" --confirmed-ticker "AAPL" --fixture fixtures/watchlist_cases.json
python scripts/stock_watcher.py watch-check --brand "AAPL" --fixture fixtures/watchlist_cases.json
python scripts/stock_watcher.py watch-check --brand "AAPL" --fixture fixtures/watchlist_cases.json
```

The first check establishes a baseline; the second reports the same session without an alert.

## Boundaries

The skill does not place trades, connect to brokerage accounts, bypass access controls, or make unauthorized external writes. Public-source requests should include only information needed to retrieve market data or news.

This skill does not answer non-financial questions, make requests to perform trades, speculative investment advice, or perform actions that require detailed legal, accounting, or personalized financial guidance.

## How to Read It in the Handbook

Treat this package as a Practitioner example of a local stock-data workflow:

- This `README.md` explains the user-facing purpose and end-to-end workflows.
- [`SKILL.md`](./SKILL.md) defines when Codex should invoke the skill and how it should behave.
- [`scripts/stock_watcher.py`](./scripts/stock_watcher.py) implements the CLI, data handling, and reporting.
- [`references/`](./references/) documents Yahoo Finance sources and limitations.
- [`fixtures/`](./fixtures/watchlist_cases.json) and [`tests/`](./tests/) support offline examples and regression checks.

The main lessons are:

1. Make activation boundaries explicit; a company mention alone is not a stock-data request.
2. Keep external data access permission-aware and read-only, and clearly label sources and limitations.
3. Use local persistence for repeatable tracking, with fixtures for offline examples.

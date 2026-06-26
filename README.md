# MCP TradingView Server

FastMCP v2 server that exposes TradingView technical indicators and OHLCV data through the `tradingview_scraper` library. The `mcp-tradingview` console entry powers Claude Desktop or any MCP-aware client.

## Quick Start

### Automated Setup (Recommended)

1. Install [uv](https://astral.sh/uv) and Python 3.11+
2. Run the setup script: `./setup.sh`
   - Installs dependencies and creates virtual environment
   - Automatically configures Claude Desktop with the MCP server
3. Restart Claude Desktop to load the new configuration

### Manual Setup

1. Install [uv](https://astral.sh/uv) and Python 3.11+
2. `uv venv --python 3.11 && source .venv/bin/activate`
3. `uv sync --dev`
4. Configure Claude Desktop (see below)

## Running

- Stdio (Claude default): `uv run mcp-tradingview`
- SSE service: `uv run mcp-tradingview --transport sse --host 0.0.0.0 --port 8000`
- HTTP service: `uv run mcp-tradingview --transport http --host 0.0.0.0 --port 8000 --path /mcp`

`FASTMCP_HOST`, `FASTMCP_PORT`, and `FASTMCP_PATH` environment variables override the bind settings when present.

## Tools

### `get_indicators`

Retrieve a full TradingView technical indicator snapshot for a symbol.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `symbol` | `str` | required | Trading symbol, e.g. `"BTCUSD"`, `"AAPL"`, `"EURUSD"` |
| `exchange` | `str` | `"BINANCE"` | Exchange name |
| `timeframe` | `str` | `"1h"` | Chart timeframe: `"1m"`, `"5m"`, `"15m"`, `"30m"`, `"1h"`, `"4h"`, `"1d"`, `"1w"`, `"1M"` |
| `all_indicators` | `bool` | `True` | Fetch the full indicator set |
| `export_result` | `bool` | `False` | Write the raw JSON payload to `export/` |

**Return shape:**

```json
{
  "success": true,
  "symbol": "BTCUSD",
  "exchange": "BINANCE",
  "timeframe": "1h",
  "indicators": { "RSI": 55.4, "MACD.macd": 123.5, ... }
}
```

**Example:**

```python
await get_indicators("BTCUSD", exchange="BINANCE", timeframe="4h")
```

### `get_specific_indicators`

Retrieve a filtered subset of indicators by name. Matching is case-insensitive and substring-based, so `"RSI"` matches `"RSI"`, `"RSI[1]"`, and `"Stoch.RSI.K"`.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `symbol` | `str` | required | Trading symbol |
| `indicators` | `list[str]` | required | Indicator names to keep, e.g. `["RSI", "MACD", "EMA20"]` |
| `exchange` | `str` | `"BINANCE"` | Exchange name |
| `timeframe` | `str` | `"1h"` | Chart timeframe |
| `export_result` | `bool` | `False` | Write the raw JSON payload to `export/` |

**Return shape:**

```json
{
  "success": true,
  "symbol": "AAPL",
  "exchange": "NASDAQ",
  "timeframe": "1d",
  "requested_indicators": ["RSI", "MACD"],
  "indicators": { "RSI": 55.4, "MACD.macd": 123.5, "MACD.signal": 120.0 }
}
```

**Example:**

```python
await get_specific_indicators("AAPL", indicators=["RSI", "MACD.macd", "EMA20"], exchange="NASDAQ")
```

### `get_historical_data`

Stream OHLCV candlestick records for a symbol using the native `Streamer` timeframe support.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `symbol` | `str` | required | Trading symbol |
| `exchange` | `str` | `"BINANCE"` | Exchange name |
| `timeframe` | `str` | `"1h"` | Candle timeframe |
| `max_records` | `int` | `100` | Maximum candles to return |
| `export_result` | `bool` | `False` | Generate a JSON export path in the response |

**Return shape:**

```json
{
  "success": true,
  "symbol": "BTCUSD",
  "exchange": "BINANCE",
  "timeframe": "5m",
  "records_collected": 3,
  "data": [
    {"index": 0, "timestamp": 1700000000, "open": 65000, "high": 66000, "low": 64000, "close": 65500, "volume": 100.5}
  ],
  "export_file": "export/ohlc_btcusd_20240101-120000.json"
}
```

**Example:**

```python
await get_historical_data("BTCUSD", timeframe="4h", max_records=50)
```

### `screener`

Evaluate a boolean filter expression across many symbols in one call and return the symbols that match. Concurrency is bounded to keep the load polite.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `symbols` | `list[str]` | required | Symbols to evaluate, max 100 |
| `filter` | `str` | required | Boolean expression over indicator names, e.g. `"RSI < 30 AND EMA20 > EMA50"` |
| `exchange` | `str` | `"BINANCE"` | Exchange name |
| `timeframe` | `str` | `"1h"` | Chart timeframe |
| `all_indicators` | `bool` | `True` | Fetch the full indicator set for each symbol |
| `max_concurrency` | `int` | `10` | Max parallel scraper calls (1–20) |

**Filter syntax**

- Comparison operators: `<`, `<=`, `>`, `>=`, `==`, `!=`
- Logical operators: `AND`, `OR`, `NOT` (case-insensitive)
- Parentheses for grouping
- Dotted indicator names: `MACD.macd > MACD.signal`
- Historical offsets: `RSI[1] < 30` (uses the previous period)

**Return shape:**

```json
{
  "success": true,
  "exchange": "BINANCE",
  "timeframe": "1h",
  "filter": "RSI < 30 AND EMA20 > EMA50",
  "total_evaluated": 3,
  "match_count": 1,
  "matches": ["ETHUSD"],
  "errors": []
}
```

**Example:**

```python
await screener(
    ["BTCUSD", "ETHUSD", "SOLUSDT"],
    filter="RSI < 30 AND EMA20 > EMA50",
    exchange="BINANCE",
    timeframe="1h"
)
```

### `batch_indicators`

Fetch a chosen indicator set for many symbols in one call and return a tidy table with one row per `(symbol, indicator)`.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `symbols` | `list[str]` | required | Symbols to evaluate, max 100 |
| `indicators` | `list[str]` | required | Indicator names to fetch, e.g. `["RSI", "MACD.macd"]`, max 50 |
| `exchange` | `str` | `"BINANCE"` | Exchange name |
| `timeframe` | `str` | `"1h"` | Chart timeframe |
| `max_concurrency` | `int` | `10` | Max parallel scraper calls (1–20) |

Matching is case-insensitive and exact per indicator name (so `RSI` returns `RSI` but not `RSI[1]` or `Stoch.RSI.K`).

**Return shape:**

```json
{
  "success": true,
  "exchange": "BINANCE",
  "timeframe": "1h",
  "requested_indicators": ["RSI", "MACD.macd"],
  "total_symbols": 2,
  "rows": 4,
  "table": [
    {"symbol": "BTCUSD", "exchange": "BINANCE", "timeframe": "1h", "indicator": "RSI", "value": 55.4},
    {"symbol": "BTCUSD", "exchange": "BINANCE", "timeframe": "1h", "indicator": "MACD.macd", "value": 123.5},
    {"symbol": "ETHUSD", "exchange": "BINANCE", "timeframe": "1h", "indicator": "RSI", "value": 52.1},
    {"symbol": "ETHUSD", "exchange": "BINANCE", "timeframe": "1h", "indicator": "MACD.macd", "value": 98.7}
  ],
  "errors": []
}
```

**Example:**

```python
await batch_indicators(
    ["BTCUSD", "ETHUSD", "SOLUSDT"],
    indicators=["RSI", "MACD.macd", "EMA20"],
    exchange="BINANCE",
    timeframe="4h"
)
```

## Resources & Exports

- Resource `indicators://{symbol}` emits a formatted indicator report using `get_indicators` defaults.
- When `export_result=True`, JSON payloads are written to `export/`; keep large archives out of version control.

## Claude Desktop

Add the server to `claude_desktop_config.json`. Here are the recommended configurations:

### Using Claude Code CLI (Easiest)

```bash
claude mcp add tradingview -- uvx --from /absolute/path/to/mcp-tradingview-server mcp-tradingview
```

Or with uv run:

```bash
claude mcp add tradingview -- uv run mcp-tradingview --cwd /absolute/path/to/mcp-tradingview-server
```

### Manual Configuration

### Stdio Transport (Recommended)

```json
{
  "mcpServers": {
    "tradingview": {
      "command": "uvx",
      "args": ["--from", "/absolute/path/to/mcp-tradingview-server", "mcp-tradingview"]
    }
  }
}
```

Alternative with uv run:

```json
{
  "mcpServers": {
    "tradingview": {
      "command": "uv",
      "args": ["run", "mcp-tradingview"],
      "cwd": "/absolute/path/to/mcp-tradingview-server"
    }
  }
}
```

### HTTP Transport

```json
{
  "mcpServers": {
    "tradingview": {
      "command": "uv",
      "args": ["run", "mcp-tradingview", "--transport", "http", "--host", "0.0.0.0", "--port", "8001", "--path", "/mcp"],
      "cwd": "/absolute/path/to/mcp-tradingview-server"
    }
  }
}
```

Restart Claude Desktop after updating the configuration. The bundled `CLAUDE.md` provides extra guidance the model can reference while chatting.

## Development

- `uv run pytest` runs the E2E suite in `tests/test_e2e.py`. The suite boots the server over stdio with mocked `tradingview_scraper` responses, so it runs fully offline.
- `uv run pytest --cov-report=html` generates an HTML coverage report in `htmlcov/`.
- `test_server.py` is a standalone manual smoke-test script; it is not run by pytest.
- Use `logging.getLogger(__name__)` for diagnostics; avoid printing secrets.
- Refer to `export/` for captured fixtures when updating tests or documentation.

## License

This project is provided as-is for educational and research purposes.

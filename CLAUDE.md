# Claude MCP TradingView Server Documentation

This document provides guidance for Claude AI when working with the MCP TradingView Server.

## Overview

This MCP server provides access to TradingView technical indicators, historical data, real-time streaming, and webhook alerts.

**Core tools:**
- `get_indicators`: Fetches all technical indicators for a trading symbol
- `get_specific_indicators`: Retrieves specific named indicators
- `get_historical_data`: Collects real-time OHLCV (candlestick) data
- `screener`: Filters many symbols by an indicator expression
- `batch_indicators`: Fetches a chosen indicator set for many symbols
- `stream_indicators`: Streams real-time indicator updates over a WebSocket
- `set_alert`: Registers a price/indicator condition that POSTs to a webhook
- `list_alerts`: Lists registered alerts
- `delete_alert`: Removes an alert by id

## Claude Workflow

```mermaid
flowchart TD
    Start([User asks about trading analysis]) --> Question{Need historical price data?}
    
    Question -->|Yes| Historical[Use get_historical_data]
    Historical --> Timeframe[Specify timeframe and records]
    Timeframe --> Stream[Stream OHLCV data]
    
    Question -->|No| Specific{Need specific indicators?}
    Specific -->|Yes| SpecificTool[Use get_specific_indicators]
    SpecificTool --> Filter[Filter to requested indicators<br/>RSI, MACD, Bollinger Bands, etc.]
    
    Specific -->|No| All[Use get_indicators]
    All --> Comprehensive[Get all available indicators<br/>Comprehensive technical analysis]
    
    Stream --> Process[Process and analyze data]
    Filter --> Process
    Comprehensive --> Process
    
    Process --> Export{Export data needed?}
    Export -->|Yes| SetExport[Set export_result=True]
    SetExport --> GenFile[Generate JSON file]
    GenFile --> FileLocation[Provide file location]
    FileLocation --> Analysis
    
    Export -->|No| Analysis[Provide analysis and interpretation]
    Analysis --> Recommendations[Include trading recommendations]
    Recommendations --> Signals[Explain technical signals]
    Signals --> End([Complete])
    
    classDef startEnd fill:#e8f5e8
    classDef decision fill:#fff3e0
    classDef process fill:#e3f2fd
    classDef tool fill:#f3e5f5
    
    class Start,End startEnd
    class Question,Specific,Export decision
    class Process,Analysis,Recommendations,Signals process
    class Historical,SpecificTool,All tool
```

> **📝 Best Practices:**
> - **Crypto Symbols**: Always use full trading pairs (BTCUSD, not BTC)
> - **Timeframe Selection**:
>   - 1m-15m: Scalping
>   - 30m-1h: Day trading  
>   - 4h-1d: Swing trading
>   - 1w-1M: Long-term analysis

## Available Tools

### 1. get_indicators
Retrieves all available technical indicators for a given symbol.

**Parameters:**
- `symbol` (required): Trading symbol (e.g., "BTCUSD", "AAPL", "EURUSD")
- `exchange` (optional): Exchange name (default: "BINANCE")
- `timeframe` (optional): Chart timeframe (default: "1h")
- `all_indicators` (optional): Whether to fetch all indicators (default: true)
- `export_result` (optional): Export to JSON file (default: false)

**Example usage:**
```python
await get_indicators("BTCUSD", exchange="BINANCE", timeframe="4h")
```

### 2. get_specific_indicators
Retrieves specific technical indicators by name.

**Parameters:**
- `symbol` (required): Trading symbol
- `indicators` (required): List of indicator names to fetch (e.g., ["RSI", "MACD", "BB"])
- `exchange` (optional): Exchange name (default: "BINANCE")
- `timeframe` (optional): Chart timeframe (default: "1h")
- `export_result` (optional): Export to JSON file (default: false)

**Example usage:**
```python
await get_specific_indicators("AAPL", indicators=["RSI", "MACD.macd", "EMA20"], exchange="NASDAQ")
```

### 3. get_historical_data
Retrieves real-time OHLCV (Open, High, Low, Close, Volume) data stream for a given symbol and converts it to the requested timeframe.

**Parameters:**
- `symbol` (required): Trading symbol (e.g., "BTCUSD", "AAPL")
- `exchange` (optional): Exchange name (default: "BINANCE")
- `timeframe` (optional): Timeframe for candles (default: "1h") - Options: "1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d", "1w", "1M"
- `max_records` (optional): Maximum number of OHLC records to collect in the requested timeframe (default: 100)
- `export_result` (optional): Export to JSON file (default: false)

**Example usage:**
```python
await get_historical_data("BTCUSD", exchange="BINANCE", timeframe="4h", max_records=50)
```

**How it works**: 
- Uses TradingView's native Streamer class which supports timeframes directly
- Efficiently requests data in your specified timeframe without over-collecting
- The streaming connection provides real-time OHLCV data
- Data is automatically aggregated to the requested timeframe by the underlying library

**Data structure**: Each candle includes:
- `timestamp`: Unix timestamp of the candle
- `open`: Opening price
- `high`: Highest price in the period
- `low`: Lowest price in the period
- `close`: Closing price
- `volume`: Total trading volume in the period
- `index`: Candle index
- Additional metadata from the stream

### 4. screener
Screen a list of symbols using a boolean filter expression over their indicator values.

**Parameters:**
- `symbols` (required): List of trading symbols
- `filter` (required): Boolean expression, e.g. `"RSI < 30 AND EMA20 > EMA50"`
- `exchange` (optional): Exchange name (default: "BINANCE")
- `timeframe` (optional): Chart timeframe (default: "1h")
- `all_indicators` (optional): Fetch full indicator set (default: true)
- `max_concurrency` (optional): Max parallel scraper calls (default: 10)

**Example usage:**
```python
await screener(["BTCUSD", "ETHUSD"], filter="RSI < 30 AND EMA20 > EMA50")
```

### 5. batch_indicators
Fetch a chosen indicator set for many symbols in a single call.

**Parameters:**
- `symbols` (required): List of trading symbols
- `indicators` (required): List of indicator names, e.g. `["RSI", "MACD.macd"]`
- `exchange` (optional): Exchange name (default: "BINANCE")
- `timeframe` (optional): Chart timeframe (default: "1h")
- `max_concurrency` (optional): Max parallel scraper calls (default: 10)

**Example usage:**
```python
await batch_indicators(["BTCUSD", "ETHUSD"], indicators=["RSI", "MACD.macd"])
```

### 6. stream_indicators
Open a real-time TradingView WebSocket stream for a symbol and collect indicator updates as they change. The stream combines live OHLCV data with periodic indicator snapshots.

**Parameters:**
- `symbol` (required): Trading symbol (e.g., "BTCUSD", "EURUSD")
- `indicators` (required): List of indicator names to watch
- `exchange` (optional): Exchange name (default: "BINANCE")
- `timeframe` (optional): Chart timeframe (default: "1h")
- `duration_seconds` (optional): How long to stream (default: 30)
- `max_updates` (optional): Max updates to collect (default: 100)
- `indicator_poll_interval` (optional): Seconds between indicator polls (default: 5.0)

**Example usage:**
```python
await stream_indicators("BTCUSD", indicators=["RSI", "MACD.macd"], duration_seconds=60)
```

### 7. set_alert
Register a price or indicator condition that fires a webhook when it becomes true. Alerts are persisted in SQLite and evaluated continuously by the background alert engine.

**Parameters:**
- `symbol` (required): Trading symbol
- `condition` (required): Boolean indicator expression, e.g. `"RSI < 30"`
- `webhook_url` (required): URL to POST to when the alert fires
- `indicators` (required): Indicator names referenced by the condition
- `exchange` (optional): Exchange name (default: "BINANCE")
- `timeframe` (optional): Chart timeframe (default: "1h")
- `max_triggers` (optional): Maximum number of times the alert may fire
- `cooldown_seconds` (optional): Minimum seconds between repeat triggers (default: 0)

**Example usage:**
```python
await set_alert(
    "EURUSD",
    condition="RSI < 30",
    webhook_url="https://example.com/webhook",
    indicators=["RSI"],
    exchange="FX",
    cooldown_seconds=300
)
```

### 8. list_alerts
List all registered alerts.

**Parameters:**
- `enabled_only` (optional): If True, return only enabled alerts (default: false)

**Example usage:**
```python
await list_alerts(enabled_only=True)
```

### 9. delete_alert
Delete an alert by id.

**Parameters:**
- `alert_id` (required): The id of the alert to delete

**Example usage:**
```python
await delete_alert(1)
```

## Available Resources

### indicators://{symbol}
Returns formatted text output of current indicator values for a symbol.

**Example:** `indicators://BTCUSD`

## Supported Exchanges

Common exchanges include:
- Crypto: BINANCE, COINBASE, KRAKEN, BYBIT, KUCOIN, OKX
- Stock: NASDAQ, NYSE, AMEX
- Forex: FX, OANDA
- And many more available on TradingView

## Supported Timeframes

- Minutes: 1m, 5m, 15m, 30m
- Hours: 1h, 4h
- Days: 1d
- Weeks: 1w
- Months: 1M

## Available Indicators

The server returns a comprehensive set of technical indicators. When using `get_specific_indicators`, you can request any of these by their key names:

### Moving Averages
- `EMA10`, `EMA20`, `EMA30`, `EMA50`, `EMA100`, `EMA200`: Exponential Moving Averages
- `SMA10`, `SMA20`, `SMA30`, `SMA50`, `SMA100`, `SMA200`: Simple Moving Averages
- `HullMA9`: Hull Moving Average
- `VWMA`: Volume Weighted Moving Average

### Momentum Indicators
- `RSI`: Relative Strength Index (current and [1] for previous)
- `Stoch.K`, `Stoch.D`: Stochastic Oscillator K and D values
- `Stoch.RSI.K`: Stochastic RSI
- `CCI20`: Commodity Channel Index
- `Mom`: Momentum indicator
- `UO`: Ultimate Oscillator
- `W.R`: Williams %R

### Trend Indicators
- `ADX`: Average Directional Index
- `ADX+DI`, `ADX-DI`: Directional Movement indicators
- `MACD.macd`, `MACD.signal`: MACD line and signal line
- `AO`: Awesome Oscillator

### Other Indicators
- `BBPower`: Bollinger Bands Power
- `Ichimoku.BLine`: Ichimoku Base Line
- `close`: Current close price

### Pivot Points
Multiple pivot point calculations are available:
- `Pivot.M.Classic.*`: Classic pivot points (R1-R3, S1-S3, Middle)
- `Pivot.M.Fibonacci.*`: Fibonacci pivot points
- `Pivot.M.Camarilla.*`: Camarilla pivot points
- `Pivot.M.Woodie.*`: Woodie's pivot points
- `Pivot.M.Demark.*`: Demark pivot points

### Recommendations
- `Recommend.All`: Overall recommendation score
- `Recommend.MA`: Moving average recommendation
- `Recommend.Other`: Other indicators recommendation
- `Rec.*`: Individual indicator recommendations (BBPower, HullMA9, Ichimoku, etc.)

**Note**: Historical values are available using `[1]`, `[2]` suffixes for previous periods.

## Usage Guidelines

1. **Symbol Format**: Use standard TradingView symbol notation
   - Crypto: Use full trading pairs like "BTCUSD", "ETHUSD", "SOLUSDT", "EGLDUSDT" (not just "EGLD")
   - Stocks: "AAPL", "TSLA", "MSFT"
   - Forex: "EURUSD", "GBPUSD"
   - Note: Single asset symbols without a quote currency (e.g., "EGLD", "BTC") will fail

2. **Exchange Selection**: Choose the appropriate exchange for accurate data
   - For crypto, BINANCE is usually a good default
   - For US stocks, use NASDAQ or NYSE
   - For forex, use FX or OANDA

3. **Timeframe Selection**: Match timeframe to analysis needs
   - Scalping: 1m, 5m
   - Day trading: 15m, 30m, 1h
   - Swing trading: 4h, 1d
   - Long-term: 1w, 1M

4. **Error Handling**: The tools return success/error status
   - Check the "success" field in responses
   - Error messages are provided in the "error" field

## Example Prompts

When users ask about technical indicators or historical data, you can use these patterns:

1. "What are the indicators for Bitcoin?"
   → Use `get_indicators("BTCUSD")`

2. "Show me the RSI and MACD for Apple stock"
   → Use `get_specific_indicators("AAPL", indicators=["RSI", "MACD.macd", "MACD.signal"], exchange="NASDAQ")`

3. "Get 4-hour chart indicators for Ethereum"
   → Use `get_indicators("ETHUSD", timeframe="4h")`

4. "Get historical price data for Bitcoin"
   → Use `get_historical_data("BTCUSD", max_records=100)`

5. "Collect OHLCV data for Tesla and save to file"
   → Use `get_historical_data("TSLA", exchange="NASDAQ", max_records=200, export_result=True)`

6. "Stream real-time candlestick data for EURUSD"
   → Use `get_historical_data("EURUSD", exchange="FX", max_records=50)`

7. "Stream RSI updates for Bitcoin for the next minute"
   → Use `stream_indicators("BTCUSD", indicators=["RSI"], duration_seconds=60)`

8. "Alert me when RSI on EURUSD drops below 30"
   → Use `set_alert("EURUSD", condition="RSI < 30", webhook_url="https://example.com/webhook", indicators=["RSI"], exchange="FX", cooldown_seconds=300)`

9. "Show my active alerts"
   → Use `list_alerts(enabled_only=True)`

10. "Remove alert 3"
   → Use `delete_alert(3)`

## Best Practices

1. Always specify the exchange when known for more accurate data
2. Use appropriate timeframes based on the user's trading style
3. When users ask for "analysis", provide both the raw indicators and interpretation
4. For crypto pairs, default to BINANCE unless specified otherwise
5. For specific indicators, use get_specific_indicators to reduce data overhead
6. For historical price data, get_historical_data efficiently streams data in the requested timeframe
7. Use full trading pairs for crypto (e.g., "BTCUSD", not "BTC") to avoid API errors
8. For streaming, request only the indicators you need to minimize polling overhead
9. For alerts, use `cooldown_seconds` to avoid a flood of webhook calls when a condition oscillates
10. Always include all indicator names referenced in an alert `condition` in the `indicators` list
11. Use `max_triggers` for one-shot or limited-use alerts

## Limitations

- The server fetches real-time data from TradingView
- Some exotic symbols or exchanges might not be available
- Data accuracy depends on TradingView's data feed
- Rate limiting may apply for excessive requests

## Testing

To verify the server is working:
```
get_indicators("BTCUSD", exchange="BINANCE", timeframe="1h")
```

This should return a comprehensive set of technical indicators for Bitcoin.
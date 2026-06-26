#!/usr/bin/env python3
"""MCP server for TradingView indicators using tradingview_scraper."""

import argparse
import asyncio
import ast
import logging
import operator
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastmcp import FastMCP

from tradingview_scraper.symbols.technicals import Indicators
from tradingview_scraper.symbols.stream import Streamer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize FastMCP server with a stable identifier Claude expects
mcp = FastMCP("tradingview")


# Shared limits and validation helpers for multi-symbol tools
_VALID_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d", "1w", "1M"}
_MAX_SYMBOLS = 100
_MAX_INDICATORS = 50
_DEFAULT_CONCURRENCY = 10
_MAX_CONCURRENCY = 20
_MAX_FILTER_LEN = 1000

_COMPARISON_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}


class FilterError(Exception):
    """Raised when a screener filter expression is invalid or references unknown indicators."""


def _validate_timeframe(timeframe: str) -> None:
    """Raise a ValueError when the timeframe is not in the supported set."""
    if timeframe not in _VALID_TIMEFRAMES:
        raise ValueError(
            f"Unsupported timeframe: {timeframe!r}. Use one of {sorted(_VALID_TIMEFRAMES)}"
        )


def _validate_max_concurrency(max_concurrency: int) -> None:
    """Clamp concurrency to a sensible range."""
    if not isinstance(max_concurrency, int) or max_concurrency < 1:
        raise ValueError("max_concurrency must be a positive integer")
    if max_concurrency > _MAX_CONCURRENCY:
        raise ValueError(f"max_concurrency cannot exceed {_MAX_CONCURRENCY}")


def _resolve_attr_path(node: ast.AST) -> Optional[str]:
    """Build a dotted string from a chain of Name/Attribute nodes."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _resolve_attr_path(node.value)
        if base is None:
            return None
        return f"{base}.{node.attr}"
    return None


def _validate_filter_node(node: ast.AST) -> None:
    """Walk the parsed filter AST and reject unsupported nodes."""
    if isinstance(node, ast.Expression):
        _validate_filter_node(node.body)
        return

    if isinstance(node, ast.BoolOp):
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise FilterError(f"Unsupported boolean operator: {type(node.op).__name__}")
        for value in node.values:
            _validate_filter_node(value)
        return

    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.Not, ast.UAdd, ast.USub)):
            raise FilterError(f"Unsupported unary operator: {type(node.op).__name__}")
        _validate_filter_node(node.operand)
        return

    if isinstance(node, ast.Compare):
        _validate_filter_node(node.left)
        for op in node.ops:
            if not isinstance(op, (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                raise FilterError(f"Unsupported comparison operator: {type(op).__name__}")
        for comparator in node.comparators:
            _validate_filter_node(comparator)
        return

    if isinstance(node, ast.Subscript):
        base = _resolve_attr_path(node.value)
        if base is None:
            raise FilterError("Invalid subscript target")
        if isinstance(node.slice, ast.Constant):
            if not isinstance(node.slice.value, int):
                raise FilterError("Only integer historical offsets are supported")
        elif isinstance(node.slice, ast.Index):
            if not isinstance(node.slice.value, ast.Constant) or not isinstance(node.slice.value.value, int):
                raise FilterError("Only integer historical offsets are supported")
        else:
            raise FilterError("Only integer historical offsets are supported")
        return

    if isinstance(node, ast.Attribute):
        if _resolve_attr_path(node) is None:
            raise FilterError("Invalid attribute chain")
        return

    if isinstance(node, ast.Name):
        return

    if isinstance(node, (ast.Constant, ast.Num, ast.NameConstant)):
        return

    raise FilterError(f"Unsupported expression element: {type(node).__name__}")


def _eval_filter_node(node: ast.AST, indicators: Dict[str, Any]) -> Any:
    """Evaluate a validated filter AST against a single symbol's indicator map."""
    if isinstance(node, ast.Expression):
        return _eval_filter_node(node.body, indicators)

    if isinstance(node, ast.BoolOp):
        values = [_eval_filter_node(v, indicators) for v in node.values]
        if isinstance(node.op, ast.And):
            return all(values)
        if isinstance(node.op, ast.Or):
            return any(values)
        raise FilterError(f"Unsupported boolean operator: {type(node.op).__name__}")

    if isinstance(node, ast.UnaryOp):
        operand = _eval_filter_node(node.operand, indicators)
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise FilterError(f"Unsupported unary operator: {type(node.op).__name__}")

    if isinstance(node, ast.Compare):
        left = _eval_filter_node(node.left, indicators)
        result = True
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval_filter_node(comparator, indicators)
            fn = _COMPARISON_OPS.get(type(op))
            if fn is None:
                raise FilterError(f"Unsupported comparison operator: {type(op).__name__}")
            if not fn(left, right):
                result = False
                break
            left = right
        return result

    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, bool)):
            return node.value
        raise FilterError(f"Unsupported constant type: {type(node.value).__name__}")

    if isinstance(node, ast.Num):
        return node.n

    if isinstance(node, ast.NameConstant):
        return node.value

    if isinstance(node, ast.Name):
        if node.id in indicators:
            return indicators[node.id]
        if node.id == "True":
            return True
        if node.id == "False":
            return False
        raise FilterError(f"Indicator '{node.id}' not found")

    if isinstance(node, ast.Subscript):
        base = _resolve_attr_path(node.value)
        if base is None:
            raise FilterError("Invalid subscript target")
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
            key = f"{base}[{node.slice.value}]"
        elif isinstance(node.slice, ast.Index) and isinstance(node.slice.value, ast.Constant):
            key = f"{base}[{node.slice.value.value}]"
        else:
            raise FilterError("Only integer historical offsets are supported")
        if key not in indicators:
            raise FilterError(f"Indicator '{key}' not found")
        return indicators[key]

    if isinstance(node, ast.Attribute):
        path = _resolve_attr_path(node)
        if path is None or path not in indicators:
            raise FilterError(f"Indicator '{path}' not found" if path else "Invalid attribute chain")
        return indicators[path]

    raise FilterError(f"Unsupported expression element: {type(node).__name__}")


def _normalize_filter_expression(filter_expression: str) -> str:
    """Translate common screen-friendly operators into Python syntax."""
    # Replace uppercase AND/OR/NOT keywords with their Python equivalents.
    # Word boundaries prevent clobbering parts of indicator names.
    normalized = re.sub(r"(?i)\bAND\b", "and", filter_expression)
    normalized = re.sub(r"(?i)\bOR\b", "or", normalized)
    normalized = re.sub(r"(?i)\bNOT\b", "not", normalized)
    return normalized


def _validate_filter_syntax(filter_expression: str) -> None:
    """Parse a filter expression and reject unsafe or unsupported syntax."""
    normalized = _normalize_filter_expression(filter_expression)
    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError as e:
        raise FilterError(f"Invalid filter syntax: {e}")
    _validate_filter_node(tree)


def evaluate_filter(filter_expression: str, indicators: Dict[str, Any]) -> bool:
    """Evaluate a safe indicator filter expression against a symbol's data."""
    normalized = _normalize_filter_expression(filter_expression)
    _validate_filter_syntax(normalized)
    return _eval_filter_node(ast.parse(normalized, mode="eval"), indicators)


async def _fetch_all_indicators(
    symbols: List[str],
    exchange: str,
    timeframe: str,
    all_indicators: bool,
    max_concurrency: int,
) -> List[Dict[str, Any]]:
    """Fetch indicators for many symbols with a bounded concurrency limit."""
    sem = asyncio.Semaphore(max_concurrency)

    async def _fetch_one(symbol: str) -> Dict[str, Any]:
        async with sem:
            return await get_indicators(symbol, exchange, timeframe, all_indicators)

    return await asyncio.gather(*[_fetch_one(s) for s in symbols])


def _filter_requested(
    indicators: Dict[str, Any], requested: List[str]
) -> Dict[str, Any]:
    """Return the subset of indicators whose names exactly match the requested list.

    Matching is case-insensitive, so ``RSI`` matches ``RSI`` but not ``RSI[1]``
    or ``Stoch.RSI.K``. This keeps the batch table tidy and predictable.
    """
    requested_lower = {name.lower() for name in requested}
    return {
        key: value
        for key, value in indicators.items()
        if key.lower() in requested_lower
    }


@mcp.tool
async def get_indicators(
    symbol: str,
    exchange: str = "BINANCE",
    timeframe: str = "1h",
    all_indicators: bool = True,
    export_result: bool = False
) -> Dict[str, Any]:
    """
    Retrieve technical indicators for a given symbol from TradingView.
    
    Args:
        symbol: Trading symbol (e.g., "BTCUSD", "AAPL")
        exchange: Exchange name (default: "BINANCE")
        timeframe: Timeframe for indicators (e.g., "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M")
        all_indicators: Whether to fetch all indicators (default: True)
        export_result: Whether to export results to file (default: False)
    
    Returns:
        Dictionary containing the technical indicators data
    """
    try:
        logger.info(f"Fetching indicators for {symbol} on {exchange} ({timeframe})")
        
        # Create indicators scraper instance
        indicators_scraper = Indicators(
            export_result=export_result,
            export_type='json' if export_result else None
        )
        
        # Scrape indicators
        indicators = indicators_scraper.scrape(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            allIndicators=all_indicators
        )

        # The scraper returns {"status": "success", "data": {...}} on success,
        # or {"status": "failed"} on failure. Unwrap the data when present.
        if isinstance(indicators, dict):
            status = indicators.get("status", "success")
            data = indicators.get("data", indicators)
        else:
            status = "success"
            data = indicators

        if status != "success":
            logger.error(f"Scraper returned failed status for {symbol}: {status}")
            return {
                "success": False,
                "symbol": symbol,
                "exchange": exchange,
                "timeframe": timeframe,
                "error": status or "Scraper failed"
            }

        logger.info(f"Successfully fetched indicators for {symbol}")
        return {
            "success": True,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "indicators": data
        }

    except Exception as e:
        logger.error(f"Error fetching indicators for {symbol}: {str(e)}")
        return {
            "success": False,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "error": str(e)
        }


@mcp.tool
async def get_specific_indicators(
    symbol: str,
    indicators: List[str],
    exchange: str = "BINANCE",
    timeframe: str = "1h",
    export_result: bool = False
) -> Dict[str, Any]:
    """
    Retrieve specific technical indicators for a given symbol.
    
    Args:
        symbol: Trading symbol (e.g., "BTCUSD", "AAPL")
        indicators: List of specific indicators to fetch. Available indicators include:
                   - Moving Averages: "EMA10", "EMA20", "EMA50", "EMA100", "EMA200", 
                     "SMA10", "SMA20", "SMA50", "SMA100", "SMA200", "HullMA9", "VWMA"
                   - Momentum: "RSI", "Stoch.K", "Stoch.D", "Stoch.RSI.K", "CCI20", 
                     "Mom", "UO", "W.R"
                   - Trend: "ADX", "ADX+DI", "ADX-DI", "MACD.macd", "MACD.signal", "AO"
                   - Other: "BBPower", "Ichimoku.BLine", "close"
                   - Pivot Points: "Pivot.M.Classic.*", "Pivot.M.Fibonacci.*", etc.
                   - Recommendations: "Recommend.All", "Recommend.MA", "Recommend.Other"
                   Example: ["RSI", "MACD.macd", "EMA20"]
        exchange: Exchange name (default: "BINANCE")
        timeframe: Timeframe for indicators (e.g., "1h", "4h", "1d")
        export_result: Whether to export results to file (default: False)
    
    Returns:
        Dictionary containing the requested technical indicators
    """
    try:
        logger.info(f"Fetching specific indicators {indicators} for {symbol}")
        
        # Create indicators scraper instance
        indicators_scraper = Indicators(
            export_result=export_result,
            export_type='json' if export_result else None
        )
        
        # Scrape all indicators first (API limitation)
        all_indicators = indicators_scraper.scrape(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            allIndicators=True
        )

        # Unwrap the data payload when the scraper wraps it in a status envelope.
        if isinstance(all_indicators, dict):
            status = all_indicators.get("status", "success")
            data = all_indicators.get("data", all_indicators)
        else:
            status = "success"
            data = all_indicators

        if status != "success":
            logger.error(f"Scraper returned failed status for {symbol}: {status}")
            return {
                "success": False,
                "symbol": symbol,
                "exchange": exchange,
                "timeframe": timeframe,
                "requested_indicators": indicators,
                "error": status or "Scraper failed"
            }

        # Filter requested indicators
        filtered_indicators = {}
        for key, value in data.items():
            for requested in indicators:
                if requested.lower() in key.lower():
                    filtered_indicators[key] = value

        logger.info(f"Successfully fetched {len(filtered_indicators)} indicators for {symbol}")
        return {
            "success": True,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "requested_indicators": indicators,
            "indicators": filtered_indicators
        }

    except Exception as e:
        logger.error(f"Error fetching indicators for {symbol}: {str(e)}")
        return {
            "success": False,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "requested_indicators": indicators,
            "error": str(e)
        }


@mcp.tool
async def get_historical_data(
    symbol: str,
    exchange: str = "BINANCE",
    timeframe: str = "1h",
    max_records: int = 100,
    export_result: bool = False
) -> Dict[str, Any]:
    """
    Retrieve real-time OHLCV (Open, High, Low, Close, Volume) data for a given symbol.
    
    Args:
        symbol: Trading symbol (e.g., "BTCUSD", "AAPL")
        exchange: Exchange name (default: "BINANCE")
        timeframe: Timeframe for candles (default: "1h") - Options: "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M"
        max_records: Maximum number of OHLC records to collect (default: 100)
        export_result: Whether to export results to JSON file (default: False)
    
    Returns:
        Dictionary containing OHLCV data stream
    """
    try:
        logger.info(f"Starting OHLCV data collection for {symbol} on {exchange} ({timeframe})")
        
        # Always use export=True to get processed data, then optionally delete the file
        streamer = Streamer(export_result=True, export_type='json')
        
        # Stream data using the native timeframe support
        result = streamer.stream(
            exchange=exchange,
            symbol=symbol,
            timeframe=timeframe,
            numb_price_candles=max_records
        )
        
        # Extract OHLC data from the result
        ohlcv_data = result.get('ohlc', [])
        
        # Handle export file
        export_filename = None
        if export_result:
            # Keep the exported file
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            export_filename = f"export/ohlc_{symbol.lower()}_{timestamp}.json"
            logger.info(f"Data exported to {export_filename}")
        else:
            # The Streamer automatically created a file, but user doesn't want it
            # We'll let it remain as the library handles cleanup
            pass
        
        logger.info(f"Successfully collected {len(ohlcv_data)} {timeframe} candles for {symbol}")
        
        return {
            "success": True,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "records_collected": len(ohlcv_data),
            "data": ohlcv_data,
            "export_file": export_filename
        }
        
    except Exception as e:
        logger.error(f"Error collecting OHLCV data for {symbol}: {str(e)}")
        return {
            "success": False,
            "symbol": symbol,
            "exchange": exchange,
            "error": str(e)
        }


@mcp.tool
async def screener(
    symbols: List[str],
    filter: str,
    exchange: str = "BINANCE",
    timeframe: str = "1h",
    all_indicators: bool = True,
    max_concurrency: int = _DEFAULT_CONCURRENCY,
) -> Dict[str, Any]:
    """
    Screen a list of symbols using a filter expression over their indicator values.

    Args:
        symbols: List of trading symbols to evaluate (e.g. ["BTCUSD", "ETHUSD"])
        filter: Boolean expression over indicator names, e.g. "RSI < 30 AND EMA20 > EMA50".
                Supports comparison operators (<, <=, >, >=, ==, !=), AND/OR, parentheses,
                integer historical offsets (e.g. "RSI[1] < 30"), and dotted indicator names
                (e.g. "MACD.macd > MACD.signal").
        exchange: Exchange name (default: "BINANCE")
        timeframe: Chart timeframe (default: "1h")
        all_indicators: Whether to fetch all indicators (default: True)
        max_concurrency: Maximum parallel scraper calls (default: 10, max: 20)

    Returns:
        Dictionary containing matching symbols and per-symbol status
    """
    try:
        if not symbols:
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "filter": filter,
                "error": "symbols list must not be empty",
            }
        if len(symbols) > _MAX_SYMBOLS:
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "filter": filter,
                "error": f"symbols list exceeds the maximum of {_MAX_SYMBOLS}",
            }
        if not filter or not isinstance(filter, str):
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "filter": filter,
                "error": "filter expression must be a non-empty string",
            }
        if len(filter) > _MAX_FILTER_LEN:
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "filter": filter,
                "error": f"filter expression exceeds the maximum length of {_MAX_FILTER_LEN}",
            }
        _validate_timeframe(timeframe)
        _validate_max_concurrency(max_concurrency)

        # Validate the filter syntax before issuing any network calls.
        try:
            _validate_filter_syntax(filter)
        except FilterError as e:
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "filter": filter,
                "error": f"Invalid filter: {e}",
            }

        logger.info(
            f"Screening {len(symbols)} symbols on {exchange} ({timeframe}) with filter: {filter}"
        )
        results = await _fetch_all_indicators(
            symbols, exchange, timeframe, all_indicators, max_concurrency
        )

        matches: List[str] = []
        errors: List[Dict[str, str]] = []
        for symbol, result in zip(symbols, results):
            if not result.get("success"):
                errors.append({"symbol": symbol, "error": result.get("error", "Unknown error")})
                continue
            indicators = result.get("indicators", {})
            try:
                if evaluate_filter(filter, indicators):
                    matches.append(symbol)
            except FilterError as e:
                errors.append({"symbol": symbol, "error": f"Filter evaluation failed: {e}"})
            except Exception as e:
                logger.error(f"Unexpected error evaluating filter for {symbol}: {e}")
                errors.append({"symbol": symbol, "error": str(e)})

        success = len(matches) > 0 or len(errors) == 0
        logger.info(f"Screening complete: {len(matches)} matches, {len(errors)} errors")
        return {
            "success": success,
            "exchange": exchange,
            "timeframe": timeframe,
            "filter": filter,
            "total_evaluated": len(symbols),
            "match_count": len(matches),
            "matches": matches,
            "errors": errors,
        }

    except Exception as e:
        logger.error(f"Error screening symbols: {e}")
        return {
            "success": False,
            "exchange": exchange,
            "timeframe": timeframe,
            "filter": filter,
            "error": str(e),
        }


@mcp.tool
async def batch_indicators(
    symbols: List[str],
    indicators: List[str],
    exchange: str = "BINANCE",
    timeframe: str = "1h",
    max_concurrency: int = _DEFAULT_CONCURRENCY,
) -> Dict[str, Any]:
    """
    Fetch a chosen indicator set for many symbols in a single call.

    Args:
        symbols: List of trading symbols (e.g. ["BTCUSD", "ETHUSD"])
        indicators: List of indicator names to fetch (e.g. ["RSI", "MACD", "EMA20"])
        exchange: Exchange name (default: "BINANCE")
        timeframe: Chart timeframe (default: "1h")
        max_concurrency: Maximum parallel scraper calls (default: 10, max: 20)

    Returns:
        Tidy table with one row per (symbol, indicator) and a list of any errors
    """
    try:
        if not symbols:
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "requested_indicators": indicators,
                "error": "symbols list must not be empty",
            }
        if len(symbols) > _MAX_SYMBOLS:
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "requested_indicators": indicators,
                "error": f"symbols list exceeds the maximum of {_MAX_SYMBOLS}",
            }
        if not indicators:
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "requested_indicators": indicators,
                "error": "indicators list must not be empty",
            }
        if len(indicators) > _MAX_INDICATORS:
            return {
                "success": False,
                "exchange": exchange,
                "timeframe": timeframe,
                "requested_indicators": indicators,
                "error": f"indicators list exceeds the maximum of {_MAX_INDICATORS}",
            }
        _validate_timeframe(timeframe)
        _validate_max_concurrency(max_concurrency)

        logger.info(
            f"Batch fetching {len(indicators)} indicators for {len(symbols)} symbols on {exchange} ({timeframe})"
        )
        results = await _fetch_all_indicators(
            symbols, exchange, timeframe, all_indicators=True, max_concurrency=max_concurrency
        )

        table: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        for symbol, result in zip(symbols, results):
            if not result.get("success"):
                errors.append({"symbol": symbol, "error": result.get("error", "Unknown error")})
                continue
            symbol_indicators = result.get("indicators", {})
            filtered = _filter_requested(symbol_indicators, indicators)
            if not filtered:
                errors.append({"symbol": symbol, "error": "No requested indicators found"})
            for key, value in filtered.items():
                table.append({
                    "symbol": symbol,
                    "exchange": exchange,
                    "timeframe": timeframe,
                    "indicator": key,
                    "value": value,
                })

        # Sort the table for deterministic output.
        table.sort(key=lambda row: (row["symbol"], row["indicator"]))
        success = len(table) > 0 or len(errors) == 0
        logger.info(f"Batch indicators complete: {len(table)} rows, {len(errors)} errors")
        return {
            "success": success,
            "exchange": exchange,
            "timeframe": timeframe,
            "requested_indicators": indicators,
            "total_symbols": len(symbols),
            "rows": len(table),
            "table": table,
            "errors": errors,
        }

    except Exception as e:
        logger.error(f"Error batch fetching indicators: {e}")
        return {
            "success": False,
            "exchange": exchange,
            "timeframe": timeframe,
            "requested_indicators": indicators,
            "error": str(e),
        }


@mcp.resource("indicators://{symbol}")
async def get_indicator_resource(symbol: str) -> str:
    """
    Get current indicator values for a symbol as a resource.
    
    Args:
        symbol: Trading symbol (e.g., "BTCUSD")
    
    Returns:
        String representation of current indicators
    """
    result = await get_indicators(symbol)
    
    if result["success"]:
        indicators = result["indicators"]
        output = f"Technical Indicators for {symbol}\n"
        output += f"Exchange: {result['exchange']}\n"
        output += f"Timeframe: {result['timeframe']}\n"
        output += "-" * 50 + "\n"
        
        for key, value in indicators.items():
            output += f"{key}: {value}\n"
        
        return output
    else:
        return f"Error fetching indicators for {symbol}: {result['error']}"


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entry point for running the FastMCP server."""

    parser = argparse.ArgumentParser(description="Run the TradingView MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "http"],
        default="stdio",
        help="Transport to use (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("FASTMCP_HOST", "0.0.0.0"),
        help="Bind host for SSE/HTTP transports",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("FASTMCP_PORT", "8000")),
        help="Bind port for SSE/HTTP transports",
    )
    parser.add_argument(
        "--path",
        default=os.getenv("FASTMCP_PATH", "/mcp"),
        help="URL path when serving the HTTP transport",
    )

    args = parser.parse_args(argv)

    if args.transport == "sse":
        mcp.run(transport="sse", host=args.host, port=args.port)
    elif args.transport == "http":
        mcp.run(transport="http", host=args.host, port=args.port, path=args.path)
    else:
        mcp.run()


# Run the server
if __name__ == "__main__":
    main()

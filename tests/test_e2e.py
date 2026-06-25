"""End-to-end tests for the MCP TradingView server over stdio with mocked scraper data."""

from tests.conftest import parse_resource_result, parse_tool_result
from tests.mocks import INDICATORS_DATA, OHLCV_DATA


def test_list_tools(mcp_client):
    """Every tool exported by the server must be discoverable."""
    tools = mcp_client.run(mcp_client.list_tools())
    names = {tool.name for tool in tools.tools}
    assert names == {"get_indicators", "get_specific_indicators", "get_historical_data"}


def test_get_indicators(mcp_client):
    """get_indicators returns the unwrapped indicator snapshot."""
    result = mcp_client.run(mcp_client.call_tool("get_indicators", arguments={"symbol": "BTCUSD"}))
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["symbol"] == "BTCUSD"
    assert payload["exchange"] == "BINANCE"
    assert payload["timeframe"] == "1h"
    assert payload["indicators"] == INDICATORS_DATA


def test_get_indicators_with_timeframe(mcp_client):
    """Custom exchange and timeframe are echoed back correctly."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_indicators",
            arguments={"symbol": "ETHUSD", "exchange": "COINBASE", "timeframe": "4h"},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["symbol"] == "ETHUSD"
    assert payload["exchange"] == "COINBASE"
    assert payload["timeframe"] == "4h"
    assert "RSI" in payload["indicators"]


def test_get_indicators_failure(mcp_client):
    """A failed scraper status is surfaced as success=False."""
    result = mcp_client.run(mcp_client.call_tool("get_indicators", arguments={"symbol": "INVALID"}))
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert payload["symbol"] == "INVALID"
    assert "error" in payload


def test_get_indicators_exception(mcp_client):
    """An unexpected scraper exception is caught and returned as success=False."""
    result = mcp_client.run(mcp_client.call_tool("get_indicators", arguments={"symbol": "CRASH"}))
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert payload["symbol"] == "CRASH"
    assert "scraper crashed" in payload["error"]


def test_get_specific_indicators(mcp_client):
    """get_specific_indicators filters to requested keys."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_specific_indicators",
            arguments={
                "symbol": "AAPL",
                "indicators": ["RSI", "MACD"],
                "exchange": "NASDAQ",
                "timeframe": "1d",
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["symbol"] == "AAPL"
    assert payload["exchange"] == "NASDAQ"
    assert payload["timeframe"] == "1d"
    assert payload["requested_indicators"] == ["RSI", "MACD"]

    keys = set(payload["indicators"].keys())
    # The server uses case-insensitive substring matching, so "RSI" also
    # matches "Stoch.RSI.K" and "Rec.RSI", and "MACD" matches "Rec.MACD".
    assert keys == {
        "RSI",
        "RSI[1]",
        "MACD.macd",
        "MACD.signal",
        "Rec.RSI",
        "Rec.MACD",
        "Stoch.RSI.K",
    }


def test_get_specific_indicators_case_insensitive(mcp_client):
    """Filtering is case-insensitive."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_specific_indicators",
            arguments={"symbol": "BTCUSD", "indicators": ["rsi", "ema10"]},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    keys = set(payload["indicators"].keys())
    assert keys == {"RSI", "RSI[1]", "EMA10", "Rec.RSI", "Stoch.RSI.K"}


def test_get_specific_indicators_no_match(mcp_client):
    """Unknown indicators yield an empty mapping."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_specific_indicators",
            arguments={"symbol": "BTCUSD", "indicators": ["NotARealIndicator"]},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["indicators"] == {}


def test_get_specific_indicators_failure(mcp_client):
    """A failed scraper status is surfaced for the specific-indicator path."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_specific_indicators",
            arguments={"symbol": "INVALID", "indicators": ["RSI"]},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert payload["requested_indicators"] == ["RSI"]
    assert "error" in payload


def test_get_specific_indicators_exception(mcp_client):
    """An unexpected scraper exception is caught for the specific-indicator path."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_specific_indicators",
            arguments={"symbol": "CRASH", "indicators": ["RSI"]},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert payload["requested_indicators"] == ["RSI"]
    assert "scraper crashed" in payload["error"]


def test_get_historical_data(mcp_client):
    """get_historical_data returns the requested candle records."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_historical_data",
            arguments={"symbol": "BTCUSD", "timeframe": "5m", "max_records": 3},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["symbol"] == "BTCUSD"
    assert payload["exchange"] == "BINANCE"
    assert payload["timeframe"] == "5m"
    assert payload["records_collected"] == 3
    assert payload["data"] == OHLCV_DATA[:3]
    assert payload["export_file"] is None


def test_get_historical_data_max_records(mcp_client):
    """max_records caps the number of returned candles."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_historical_data",
            arguments={"symbol": "ETHUSD", "exchange": "COINBASE", "max_records": 2},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["records_collected"] == 2
    assert len(payload["data"]) == 2


def test_get_historical_data_export(mcp_client):
    """export_result=True includes a generated export_file path."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_historical_data",
            arguments={"symbol": "ETHUSD", "max_records": 2, "export_result": True},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["records_collected"] == 2
    assert payload["export_file"] is not None
    assert payload["export_file"].startswith("export/ohlc_ethusd_")
    assert payload["export_file"].endswith(".json")


def test_get_historical_data_failure(mcp_client):
    """An exception from the streamer is surfaced as success=False."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "get_historical_data",
            arguments={"symbol": "INVALID", "max_records": 2},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert payload["symbol"] == "INVALID"
    assert "error" in payload


def test_resource_indicators(mcp_client):
    """The indicators://{symbol} resource renders a formatted report."""
    result = mcp_client.run(mcp_client.read_resource("indicators://BTCUSD"))
    text = parse_resource_result(result)

    assert "Technical Indicators for BTCUSD" in text
    assert "Exchange: BINANCE" in text
    assert "Timeframe: 1h" in text
    assert "RSI:" in text
    assert "MACD.macd:" in text


def test_resource_indicators_failure(mcp_client):
    """The resource surfaces a scraper failure as an error message."""
    result = mcp_client.run(mcp_client.read_resource("indicators://INVALID"))
    text = parse_resource_result(result)

    assert "Error fetching indicators for INVALID" in text

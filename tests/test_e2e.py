"""End-to-end tests for the MCP TradingView server over stdio with mocked scraper data."""

from tests.conftest import parse_resource_result, parse_tool_result
from tests.mocks import INDICATORS_DATA, OHLCV_DATA, SYMBOL_OVERRIDES


def test_list_tools(mcp_client):
    """Every tool exported by the server must be discoverable."""
    tools = mcp_client.run(mcp_client.list_tools())
    names = {tool.name for tool in tools.tools}
    assert names == {
        "get_indicators",
        "get_specific_indicators",
        "get_historical_data",
        "screener",
        "batch_indicators",
        "stream_indicators",
        "set_alert",
        "list_alerts",
        "delete_alert",
    }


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


# ---------------------------------------------------------------------------
# Screener tests
# ---------------------------------------------------------------------------


def test_screener_matches_with_and(mcp_client):
    """screener returns only symbols that satisfy all filter conditions."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "screener",
            arguments={
                "symbols": ["OVERSOLD", "WEAK", "BTCUSD"],
                "filter": "RSI < 30 AND EMA20 > EMA50",
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["exchange"] == "BINANCE"
    assert payload["timeframe"] == "1h"
    assert payload["filter"] == "RSI < 30 AND EMA20 > EMA50"
    assert payload["total_evaluated"] == 3
    assert payload["match_count"] == 1
    assert payload["matches"] == ["OVERSOLD"]
    assert payload["errors"] == []


def test_screener_matches_with_or(mcp_client):
    """screener supports OR logic across symbols."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "screener",
            arguments={
                "symbols": ["OVERSOLD", "WEAK", "BEARISH", "BTCUSD"],
                "filter": "RSI < 30 OR EMA20 < EMA50",
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert set(payload["matches"]) == {"OVERSOLD", "WEAK", "BEARISH"}
    assert payload["match_count"] == 3


def test_screener_historical_offset_and_dotted_names(mcp_client):
    """screener supports RSI[1] and dotted indicator names like MACD.macd."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "screener",
            arguments={
                "symbols": ["BTCUSD", "ETHUSD"],
                "filter": "RSI[1] < 60 AND MACD.macd > MACD.signal",
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert set(payload["matches"]) == {"BTCUSD", "ETHUSD"}


def test_screener_with_errors(mcp_client):
    """screener reports per-symbol failures without aborting the whole batch."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "screener",
            arguments={
                "symbols": ["OVERSOLD", "INVALID", "CRASH", "BTCUSD"],
                "filter": "RSI < 30",
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["matches"] == ["OVERSOLD"]
    assert payload["match_count"] == 1
    error_symbols = {e["symbol"] for e in payload["errors"]}
    assert error_symbols == {"INVALID", "CRASH"}


def test_screener_invalid_filter(mcp_client):
    """An unsafe or malformed filter is rejected before any network calls."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "screener",
            arguments={
                "symbols": ["BTCUSD"],
                "filter": "os.system('echo bad')",
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert "Invalid filter" in payload["error"]


def test_screener_empty_symbols(mcp_client):
    """screener rejects an empty symbol list."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "screener",
            arguments={"symbols": [], "filter": "RSI < 30"},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert "symbols list must not be empty" in payload["error"]


def test_screener_timeframe_validation(mcp_client):
    """screener validates the timeframe before fetching data."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "screener",
            arguments={
                "symbols": ["BTCUSD"],
                "filter": "RSI < 100",
                "timeframe": "10y",
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert "Unsupported timeframe" in payload["error"]


# ---------------------------------------------------------------------------
# Batch indicators tests
# ---------------------------------------------------------------------------


def test_batch_indicators_tidy_table(mcp_client):
    """batch_indicators returns a tidy table with one row per (symbol, indicator)."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "batch_indicators",
            arguments={
                "symbols": ["BTCUSD", "ETHUSD"],
                "indicators": ["RSI", "MACD.macd"],
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["exchange"] == "BINANCE"
    assert payload["timeframe"] == "1h"
    assert payload["requested_indicators"] == ["RSI", "MACD.macd"]
    assert payload["total_symbols"] == 2
    assert payload["rows"] == 4

    table = payload["table"]
    assert len(table) == 4
    keys = {(row["symbol"], row["indicator"]) for row in table}
    assert keys == {
        ("BTCUSD", "RSI"),
        ("BTCUSD", "MACD.macd"),
        ("ETHUSD", "RSI"),
        ("ETHUSD", "MACD.macd"),
    }
    for row in table:
        assert row["exchange"] == "BINANCE"
        assert row["timeframe"] == "1h"
        assert row["indicator"] in INDICATORS_DATA
        assert row["value"] == INDICATORS_DATA[row["indicator"]]


def test_batch_indicators_case_insensitive(mcp_client):
    """Indicator matching in batch_indicators is case-insensitive."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "batch_indicators",
            arguments={
                "symbols": ["BTCUSD"],
                "indicators": ["rsi", "macd.macd"],
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    indicators = {row["indicator"] for row in payload["table"]}
    assert indicators == {"RSI", "MACD.macd"}


def test_batch_indicators_with_failure(mcp_client):
    """batch_indicators records per-symbol failures but returns successful rows."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "batch_indicators",
            arguments={
                "symbols": ["BTCUSD", "INVALID", "ETHUSD"],
                "indicators": ["RSI"],
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    table_symbols = {row["symbol"] for row in payload["table"]}
    assert table_symbols == {"BTCUSD", "ETHUSD"}
    error_symbols = {e["symbol"] for e in payload["errors"]}
    assert error_symbols == {"INVALID"}


def test_batch_indicators_empty_symbols(mcp_client):
    """batch_indicators rejects an empty symbol list."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "batch_indicators",
            arguments={"symbols": [], "indicators": ["RSI"]},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert "symbols list must not be empty" in payload["error"]


def test_batch_indicators_empty_indicators(mcp_client):
    """batch_indicators rejects an empty indicator list."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "batch_indicators",
            arguments={"symbols": ["BTCUSD"], "indicators": []},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert "indicators list must not be empty" in payload["error"]


# ---------------------------------------------------------------------------
# Streaming and alert tests
# ---------------------------------------------------------------------------


def test_stream_indicators(mcp_client):
    """stream_indicators returns a finite list of synthetic updates."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "stream_indicators",
            arguments={"symbol": "BTCUSD", "indicators": ["RSI", "MACD.macd"], "duration_seconds": 5},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is True
    assert payload["symbol"] == "BTCUSD"
    assert payload["exchange"] == "BINANCE"
    assert payload["timeframe"] == "1h"
    assert payload["updates_collected"] > 0
    assert payload["updates_collected"] <= 5
    first = payload["updates"][0]
    assert "timestamp" in first
    assert "indicators" in first
    assert "RSI" in first["indicators"]
    assert "MACD.macd" in first["indicators"]
    assert "close" in first["indicators"]


def test_stream_indicators_empty_indicators(mcp_client):
    """stream_indicators rejects an empty indicator list."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "stream_indicators",
            arguments={"symbol": "BTCUSD", "indicators": []},
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert "indicators list must not be empty" in payload["error"]


def _create_test_alert(mcp_client):
    """Helper that creates a sample alert and returns its id."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "set_alert",
            arguments={
                "symbol": "EURUSD",
                "condition": "RSI < 30",
                "webhook_url": "https://example.com/webhook",
                "indicators": ["RSI"],
                "exchange": "FX",
                "timeframe": "1h",
                "cooldown_seconds": 60,
            },
        )
    )
    payload = parse_tool_result(result)
    assert payload["success"] is True
    alert = payload["alert"]
    assert alert["symbol"] == "EURUSD"
    assert alert["condition"] == "RSI < 30"
    assert alert["webhook_url"] == "https://example.com/webhook"
    assert alert["exchange"] == "FX"
    assert alert["timeframe"] == "1h"
    assert alert["enabled"] is True
    assert alert["id"] is not None
    return alert["id"]


def test_set_alert(mcp_client):
    """set_alert creates a persistent alert with a generated id."""
    _create_test_alert(mcp_client)


def test_list_and_delete_alerts(mcp_client):
    """list_alerts and delete_alert manage alert CRUD."""
    alert_id = _create_test_alert(mcp_client)

    list_result = mcp_client.run(
        mcp_client.call_tool("list_alerts", arguments={"enabled_only": False})
    )
    list_payload = parse_tool_result(list_result)
    assert list_payload["success"] is True
    assert any(a["id"] == alert_id for a in list_payload["alerts"])

    delete_result = mcp_client.run(
        mcp_client.call_tool("delete_alert", arguments={"alert_id": alert_id})
    )
    delete_payload = parse_tool_result(delete_result)
    assert delete_payload["success"] is True
    assert delete_payload["deleted"] is True

    list_result = mcp_client.run(
        mcp_client.call_tool("list_alerts", arguments={"enabled_only": False})
    )
    list_payload = parse_tool_result(list_result)
    assert not any(a["id"] == alert_id for a in list_payload["alerts"])


def test_set_alert_invalid_condition(mcp_client):
    """set_alert validates the condition syntax before persisting."""
    result = mcp_client.run(
        mcp_client.call_tool(
            "set_alert",
            arguments={
                "symbol": "BTCUSD",
                "condition": "os.system('bad')",
                "webhook_url": "https://example.com/webhook",
                "indicators": ["RSI"],
            },
        )
    )
    payload = parse_tool_result(result)

    assert payload["success"] is False
    assert "Invalid condition" in payload["error"]

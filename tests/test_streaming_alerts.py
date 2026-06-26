"""Unit tests for the streaming indicator client, alert store, and alert engine."""

import asyncio
import os
import tempfile
from datetime import datetime, timezone
from unittest import mock

import httpx
import pytest

import tests.mocks
from tests.mocks import FakeStreamClient, INDICATORS_DATA
from tradingview_server import (
    _STREAM_CLIENT_CLASS,
    Alert,
    AlertEngine,
    AlertStore,
    IndicatorUpdate,
    deliver_webhook,
    evaluate_filter,
    set_stream_client_class,
    stream_indicators,
)


@pytest.fixture
def temp_db_path():
    """Yield a temporary SQLite path and clean it up after the test."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        yield path
    finally:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


@pytest.fixture
async def alert_store(temp_db_path):
    """Create an initialized AlertStore backed by a temp database."""
    store = AlertStore(temp_db_path)
    await store.initialize()
    yield store


@pytest.fixture(autouse=True)
def reset_stream_client(monkeypatch):
    """Install fake stream client and speed up webhook retry for unit tests."""
    original = _STREAM_CLIENT_CLASS
    set_stream_client_class(FakeStreamClient)
    monkeypatch.setattr("tradingview_server.WEBHOOK_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr("tradingview_server.ALERT_ENGINE_INTERVAL_SECONDS", 0.1)
    yield
    set_stream_client_class(original)


# ---------------------------------------------------------------------------
# AlertStore CRUD
# ---------------------------------------------------------------------------


async def test_alert_store_create_and_list(alert_store):
    alert = Alert(
        id=None,
        symbol="BTCUSD",
        exchange="BINANCE",
        timeframe="1h",
        indicators=["RSI"],
        condition="RSI < 30",
        webhook_url="https://example.com/webhook",
        max_triggers=3,
        cooldown_seconds=60,
    )
    created = await alert_store.create_alert(alert)
    assert created.id is not None
    assert created.symbol == "BTCUSD"
    assert created.condition == "RSI < 30"
    assert created.trigger_count == 0

    all_alerts = await alert_store.list_alerts()
    assert len(all_alerts) == 1
    assert all_alerts[0].id == created.id

    enabled = await alert_store.list_alerts(enabled_only=True)
    assert len(enabled) == 1


async def test_alert_store_delete(alert_store):
    alert = Alert(
        id=None,
        symbol="ETHUSD",
        exchange="BINANCE",
        timeframe="1h",
        indicators=["RSI"],
        condition="RSI < 30",
        webhook_url="https://example.com/webhook",
    )
    created = await alert_store.create_alert(alert)

    assert await alert_store.delete_alert(created.id) is True
    assert await alert_store.delete_alert(created.id) is False
    assert await alert_store.list_alerts() == []


async def test_alert_store_update_trigger_and_disable(alert_store):
    alert = Alert(
        id=None,
        symbol="BTCUSD",
        exchange="BINANCE",
        timeframe="1h",
        indicators=["RSI"],
        condition="RSI < 30",
        webhook_url="https://example.com/webhook",
        max_triggers=1,
    )
    created = await alert_store.create_alert(alert)
    await alert_store.update_trigger(created.id)

    fetched = await alert_store.get_alert(created.id)
    assert fetched.trigger_count == 1
    assert fetched.last_triggered_at is not None

    await alert_store.disable_alert(created.id)
    fetched = await alert_store.get_alert(created.id)
    assert fetched.enabled is False


# ---------------------------------------------------------------------------
# Condition evaluation
# ---------------------------------------------------------------------------


def test_evaluate_filter_indicator_condition():
    indicators = {"RSI": 25.0, "EMA20": 64000.0, "EMA50": 63000.0}
    assert evaluate_filter("RSI < 30", indicators) is True
    assert evaluate_filter("RSI > 30", indicators) is False
    assert evaluate_filter("EMA20 > EMA50", indicators) is True
    assert evaluate_filter("RSI < 30 AND EMA20 > EMA50", indicators) is True


def test_evaluate_filter_missing_indicator():
    indicators = {"RSI": 25.0}
    with pytest.raises(Exception):
        evaluate_filter("MACD.macd > 0", indicators)


# ---------------------------------------------------------------------------
# Webhook delivery
# ---------------------------------------------------------------------------


async def test_deliver_webhook_success():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text="ok")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await deliver_webhook("https://example.com/hook", {"a": 1}, client) is True
    assert len(calls) == 1
    assert calls[0].method == "POST"
    await client.aclose()


async def test_deliver_webhook_retry_then_success():
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(500, text="err")
        return httpx.Response(200, text="ok")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await deliver_webhook("https://example.com/hook", {"a": 1}, client) is True
    assert len(attempts) == 2
    await client.aclose()


async def test_deliver_webhook_retry_exhausted():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="err")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await deliver_webhook("https://example.com/hook", {"a": 1}, client) is False
    await client.aclose()


# ---------------------------------------------------------------------------
# AlertEngine condition matching and webhook firing
# ---------------------------------------------------------------------------


async def test_alert_engine_fires_on_condition():
    store = mock.AsyncMock(spec=AlertStore)
    store.list_alerts = mock.AsyncMock(
        return_value=[
            Alert(
                id=1,
                symbol="BTCUSD",
                exchange="BINANCE",
                timeframe="1h",
                indicators=["RSI"],
                condition="RSI < 30",
                webhook_url="https://example.com/webhook",
                enabled=True,
                trigger_count=0,
                cooldown_seconds=0,
            )
        ]
    )
    store.update_trigger = mock.AsyncMock()

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text="ok")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    engine = AlertEngine(store, client, stream_client_class=FakeStreamClient)
    engine._shutdown.set()

    update = IndicatorUpdate(
        timestamp=datetime.now(timezone.utc).timestamp(),
        symbol="BTCUSD",
        exchange="BINANCE",
        timeframe="1h",
        indicators={"RSI": 25.0, "close": 65000.0},
    )
    await engine._evaluate_alert(store.list_alerts.return_value[0], update)

    assert store.update_trigger.called
    assert len(calls) == 1
    await client.aclose()


async def test_alert_engine_respects_cooldown():
    alert = Alert(
        id=1,
        symbol="BTCUSD",
        exchange="BINANCE",
        timeframe="1h",
        indicators=["RSI"],
        condition="RSI < 30",
        webhook_url="https://example.com/webhook",
        enabled=True,
        trigger_count=1,
        cooldown_seconds=3600,
        last_triggered_at=datetime.now(timezone.utc).isoformat(),
    )
    store = mock.AsyncMock(spec=AlertStore)
    store.update_trigger = mock.AsyncMock()

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text="ok")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    engine = AlertEngine(store, client, stream_client_class=FakeStreamClient)
    update = IndicatorUpdate(
        timestamp=datetime.now(timezone.utc).timestamp(),
        symbol="BTCUSD",
        exchange="BINANCE",
        timeframe="1h",
        indicators={"RSI": 25.0, "close": 65000.0},
    )
    await engine._evaluate_alert(alert, update)

    assert not calls
    assert not store.update_trigger.called
    await client.aclose()


async def test_alert_engine_disables_after_max_triggers():
    alert = Alert(
        id=1,
        symbol="BTCUSD",
        exchange="BINANCE",
        timeframe="1h",
        indicators=["RSI"],
        condition="RSI < 30",
        webhook_url="https://example.com/webhook",
        enabled=True,
        trigger_count=1,
        max_triggers=1,
    )
    store = mock.AsyncMock(spec=AlertStore)
    store.update_trigger = mock.AsyncMock()
    store.disable_alert = mock.AsyncMock()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="ok")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    engine = AlertEngine(store, client, stream_client_class=FakeStreamClient)
    update = IndicatorUpdate(
        timestamp=datetime.now(timezone.utc).timestamp(),
        symbol="BTCUSD",
        exchange="BINANCE",
        timeframe="1h",
        indicators={"RSI": 25.0, "close": 65000.0},
    )
    await engine._evaluate_alert(alert, update)

    store.disable_alert.assert_awaited_once_with(1)
    await client.aclose()


# ---------------------------------------------------------------------------
# stream_indicators tool with mocked WebSocket
# ---------------------------------------------------------------------------


async def test_stream_indicators_collects_mock_updates():
    result = await stream_indicators(
        "BTCUSD",
        indicators=["RSI"],
        duration_seconds=2,
        max_updates=3,
    )
    assert result["success"] is True
    assert result["symbol"] == "BTCUSD"
    assert result["updates_collected"] == 3
    for update in result["updates"]:
        assert "RSI" in update["indicators"]
        assert "close" in update["indicators"]


async def test_stream_indicators_respects_max_updates():
    result = await stream_indicators(
        "BTCUSD",
        indicators=["RSI"],
        duration_seconds=10,
        max_updates=2,
    )
    assert result["success"] is True
    assert result["updates_collected"] == 2


async def test_stream_indicators_empty_indicators():
    result = await stream_indicators("BTCUSD", indicators=[])
    assert result["success"] is False
    assert "indicators list must not be empty" in result["error"]

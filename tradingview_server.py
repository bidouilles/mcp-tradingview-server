#!/usr/bin/env python3
"""MCP server for TradingView indicators using tradingview_scraper."""

import argparse
import asyncio
import ast
import dataclasses
import json
import logging
import operator
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set, Tuple, Type

import aiosqlite
import httpx
from fastmcp import FastMCP
from fastmcp.server.lifespan import lifespan

from tradingview_scraper.symbols.technicals import Indicators
from tradingview_scraper.symbols.stream import Streamer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# Shared limits and validation helpers for multi-symbol tools
_VALID_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d", "1w", "1M"}
_MAX_SYMBOLS = 100
_MAX_INDICATORS = 50
_DEFAULT_CONCURRENCY = 10
_MAX_CONCURRENCY = 20
_MAX_FILTER_LEN = 1000

# Alerting and streaming configuration
ALERTS_DB_PATH = os.getenv("ALERTS_DB_PATH", "alerts.db")
WEBHOOK_TIMEOUT_SECONDS = float(os.getenv("WEBHOOK_TIMEOUT_SECONDS", "10.0"))
MAX_WEBHOOK_RETRIES = int(os.getenv("MAX_WEBHOOK_RETRIES", "3"))
WEBHOOK_RETRY_BACKOFF_SECONDS = float(os.getenv("WEBHOOK_RETRY_BACKOFF_SECONDS", "2.0"))
ALERT_ENGINE_INTERVAL_SECONDS = float(os.getenv("ALERT_ENGINE_INTERVAL_SECONDS", "5.0"))
DEFAULT_STREAM_DURATION_SECONDS = int(os.getenv("DEFAULT_STREAM_DURATION_SECONDS", "30"))
DEFAULT_STREAM_MAX_UPDATES = int(os.getenv("DEFAULT_STREAM_MAX_UPDATES", "100"))
DEFAULT_STREAM_INDICATOR_POLL_INTERVAL = float(
    os.getenv("DEFAULT_STREAM_INDICATOR_POLL_INTERVAL", "5.0")
)
_MAX_ALERTS = int(os.getenv("MAX_ALERTS", "1000"))
_MAX_WEBHOOK_URL_LEN = 2000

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


# ---------------------------------------------------------------------------
# Real-time streaming and alerting infrastructure
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


@dataclasses.dataclass
class IndicatorUpdate:
    """A single indicator update emitted by a streaming connection."""

    timestamp: float
    symbol: str
    exchange: str
    timeframe: str
    indicators: Dict[str, Any]


@dataclasses.dataclass
class Alert:
    """Persistent alert configuration."""

    id: Optional[int]
    symbol: str
    exchange: str
    timeframe: str
    indicators: List[str]
    condition: str
    webhook_url: str
    enabled: bool = True
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    last_triggered_at: Optional[str] = None
    trigger_count: int = 0
    max_triggers: Optional[int] = None
    cooldown_seconds: int = 0

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the alert to a JSON-friendly dictionary."""
        return {
            "id": self.id,
            "symbol": self.symbol,
            "exchange": self.exchange,
            "timeframe": self.timeframe,
            "indicators": self.indicators,
            "condition": self.condition,
            "webhook_url": self.webhook_url,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_triggered_at": self.last_triggered_at,
            "trigger_count": self.trigger_count,
            "max_triggers": self.max_triggers,
            "cooldown_seconds": self.cooldown_seconds,
        }


class AlertStore:
    """SQLite persistence for alerts using aiosqlite."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._initialized = False

    async def initialize(self) -> None:
        """Create the alerts table if it does not already exist."""
        if self._initialized:
            return
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    indicators TEXT NOT NULL,
                    condition TEXT NOT NULL,
                    webhook_url TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_triggered_at TEXT,
                    trigger_count INTEGER NOT NULL DEFAULT 0,
                    max_triggers INTEGER,
                    cooldown_seconds INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            await db.commit()
        self._initialized = True

    async def create_alert(self, alert: Alert) -> Alert:
        """Insert a new alert and return it with the generated id."""
        now = _now_iso()
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                INSERT INTO alerts (
                    symbol, exchange, timeframe, indicators, condition, webhook_url,
                    enabled, created_at, updated_at, last_triggered_at, trigger_count,
                    max_triggers, cooldown_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    alert.symbol,
                    alert.exchange,
                    alert.timeframe,
                    json.dumps(alert.indicators),
                    alert.condition,
                    alert.webhook_url,
                    1 if alert.enabled else 0,
                    now,
                    now,
                    alert.last_triggered_at,
                    alert.trigger_count,
                    alert.max_triggers,
                    alert.cooldown_seconds,
                ),
            )
            await db.commit()
            alert.id = cursor.lastrowid
            alert.created_at = now
            alert.updated_at = now
            return alert

    async def list_alerts(self, enabled_only: bool = False) -> List[Alert]:
        """Return all alerts, optionally filtered to enabled ones."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            if enabled_only:
                cursor = await db.execute(
                    "SELECT * FROM alerts WHERE enabled = 1 ORDER BY id"
                )
            else:
                cursor = await db.execute("SELECT * FROM alerts ORDER BY id")
            rows = await cursor.fetchall()
            return [self._row_to_alert(row) for row in rows]

    async def get_alert(self, alert_id: int) -> Optional[Alert]:
        """Fetch a single alert by id."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM alerts WHERE id = ?", (alert_id,)
            )
            row = await cursor.fetchone()
            return self._row_to_alert(row) if row else None

    async def delete_alert(self, alert_id: int) -> bool:
        """Delete an alert by id. Returns True if a row was removed."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "DELETE FROM alerts WHERE id = ?", (alert_id,)
            )
            await db.commit()
            return cursor.rowcount > 0

    async def update_trigger(self, alert_id: int) -> None:
        """Record that an alert has fired."""
        now = _now_iso()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE alerts
                SET last_triggered_at = ?, trigger_count = trigger_count + 1, updated_at = ?
                WHERE id = ?
                """,
                (now, now, alert_id),
            )
            await db.commit()

    async def disable_alert(self, alert_id: int) -> None:
        """Disable an alert after it exhausts its trigger budget."""
        now = _now_iso()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE alerts SET enabled = 0, updated_at = ? WHERE id = ?",
                (now, alert_id),
            )
            await db.commit()

    def _row_to_alert(self, row: aiosqlite.Row) -> Alert:
        """Convert a SQLite row into an Alert dataclass."""
        return Alert(
            id=row["id"],
            symbol=row["symbol"],
            exchange=row["exchange"],
            timeframe=row["timeframe"],
            indicators=json.loads(row["indicators"]),
            condition=row["condition"],
            webhook_url=row["webhook_url"],
            enabled=bool(row["enabled"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_triggered_at=row["last_triggered_at"],
            trigger_count=row["trigger_count"],
            max_triggers=row["max_triggers"],
            cooldown_seconds=row["cooldown_seconds"],
        )


class StreamClient:
    """Abstract, mockable interface for a TradingView real-time indicator stream."""

    def __init__(
        self,
        exchange: str,
        symbol: str,
        timeframe: str,
        indicators: Optional[List[str]] = None,
        poll_interval: float = DEFAULT_STREAM_INDICATOR_POLL_INTERVAL,
    ):
        self.exchange = exchange
        self.symbol = symbol
        self.timeframe = timeframe
        self.indicators = list(indicators) if indicators else []
        self.poll_interval = poll_interval

    async def stream(
        self, stop_event: asyncio.Event
    ) -> AsyncGenerator[IndicatorUpdate, None]:
        """Yield indicator updates until *stop_event* is set."""
        raise NotImplementedError


class TradingViewStreamClient(StreamClient):
    """Production stream client backed by the TradingView WebSocket via Streamer."""

    async def stream(
        self, stop_event: asyncio.Event
    ) -> AsyncGenerator[IndicatorUpdate, None]:
        """Stream packets from TradingView and emit indicator updates."""
        streamer = Streamer(export_result=False)
        sync_gen = streamer.stream(
            exchange=self.exchange,
            symbol=self.symbol,
            timeframe=self.timeframe,
            numb_price_candles=1,
        )
        loop = asyncio.get_event_loop()
        last_close: Optional[float] = None
        last_indicator_fetch = 0.0
        last_indicators: Dict[str, Any] = {}

        try:
            while not stop_event.is_set():
                try:
                    packet = await loop.run_in_executor(None, next, sync_gen)
                except StopIteration:
                    break
                except Exception as e:
                    logger.error(f"Stream error for {self.symbol}: {e}")
                    raise

                close = self._extract_close(packet)
                if close is not None:
                    last_close = close

                now = time.time()
                if (
                    self.indicators
                    and now - last_indicator_fetch >= self.poll_interval
                ):
                    indicators = await self._fetch_indicators()
                    if indicators:
                        last_indicators = indicators
                    last_indicator_fetch = now

                update_indicators = dict(last_indicators)
                if last_close is not None:
                    update_indicators["close"] = last_close

                if update_indicators:
                    yield IndicatorUpdate(
                        timestamp=now,
                        symbol=self.symbol,
                        exchange=self.exchange,
                        timeframe=self.timeframe,
                        indicators=update_indicators,
                    )
        finally:
            try:
                streamer.stream_obj.ws.close()
            except Exception:
                pass

    def _extract_close(self, packet: Dict[str, Any]) -> Optional[float]:
        """Pull the latest close price out of a TradingView timescale_update packet."""
        if packet.get("m") != "timescale_update":
            return None
        try:
            ohlc_data = packet["p"][1]["sds_1"]["s"]
            if ohlc_data:
                latest = ohlc_data[-1]
                return float(latest["v"][4])
        except (KeyError, IndexError, TypeError, ValueError):
            pass
        return None

    async def _fetch_indicators(self) -> Dict[str, Any]:
        """Poll the scraper for the requested indicator snapshot."""
        result = await get_specific_indicators(
            self.symbol,
            self.indicators,
            self.exchange,
            self.timeframe,
        )
        if result.get("success"):
            return result.get("indicators", {})
        return {}


# Module-level override for the stream client class. Tests replace this with a fake.
_STREAM_CLIENT_CLASS: Type[StreamClient] = TradingViewStreamClient


def set_stream_client_class(cls: Type[StreamClient]) -> None:
    """Allow tests to substitute a mockable stream client implementation."""
    global _STREAM_CLIENT_CLASS
    _STREAM_CLIENT_CLASS = cls


async def deliver_webhook(
    url: str, payload: Dict[str, Any], client: httpx.AsyncClient
) -> bool:
    """POST a JSON payload to *url* with exponential-backoff retry."""
    for attempt in range(MAX_WEBHOOK_RETRIES + 1):
        try:
            response = await client.post(
                url, json=payload, timeout=WEBHOOK_TIMEOUT_SECONDS
            )
            response.raise_for_status()
            return True
        except Exception as e:
            logger.warning(
                f"Webhook delivery to {url} failed (attempt {attempt + 1}/{MAX_WEBHOOK_RETRIES + 1}): {e}"
            )
            if attempt < MAX_WEBHOOK_RETRIES:
                await asyncio.sleep(WEBHOOK_RETRY_BACKOFF_SECONDS * (2 ** attempt))
    return False


class AlertEngine:
    """Background engine that monitors streams and fires alert webhooks."""

    def __init__(
        self,
        store: AlertStore,
        http_client: httpx.AsyncClient,
        stream_client_class: Optional[Type[StreamClient]] = None,
    ):
        self.store = store
        self.http_client = http_client
        self.stream_client_class = stream_client_class or _STREAM_CLIENT_CLASS
        self._tasks: Dict[Tuple[str, str, str], asyncio.Task] = {}
        self._shutdown = asyncio.Event()

    def shutdown(self) -> None:
        """Signal the engine to stop."""
        self._shutdown.set()

    async def run(self) -> None:
        """Main loop: refresh enabled alerts and keep a stream open per unique key."""
        await self.store.initialize()
        while not self._shutdown.is_set():
            try:
                await self._tick()
            except Exception as e:
                logger.error(f"Alert engine tick failed: {e}")
            try:
                await asyncio.wait_for(
                    self._shutdown.wait(), timeout=ALERT_ENGINE_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                pass

    async def _tick(self) -> None:
        """Restart monitoring tasks for each active alert key."""
        alerts = await self.store.list_alerts(enabled_only=True)
        by_key: Dict[Tuple[str, str, str], List[Alert]] = {}
        for alert in alerts:
            key = (alert.exchange, alert.symbol, alert.timeframe)
            by_key.setdefault(key, []).append(alert)

        # Cancel tasks for symbols that no longer have active alerts.
        active_keys = set(by_key.keys())
        for key, task in list(self._tasks.items()):
            if key not in active_keys or task.done():
                task.cancel()
                self._tasks.pop(key, None)

        # Start a monitoring task for each active key.
        for key, alert_list in by_key.items():
            if key in self._tasks and not self._tasks[key].done():
                continue
            stop_event = asyncio.Event()
            task = asyncio.create_task(
                self._monitor_stream(key, stop_event, alert_list)
            )
            self._tasks[key] = task

    async def _monitor_stream(
        self, key: Tuple[str, str, str], stop_event: asyncio.Event, alerts: List[Alert]
    ) -> None:
        """Consume a stream for one symbol and evaluate all attached alerts."""
        exchange, symbol, timeframe = key
        indicators: Set[str] = set()
        for alert in alerts:
            indicators.update(alert.indicators)

        client = self.stream_client_class(
            exchange, symbol, timeframe, list(indicators)
        )
        try:
            async for update in client.stream(stop_event):
                for alert in alerts:
                    await self._evaluate_alert(alert, update)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Alert stream monitor failed for {key}: {e}")

    async def _evaluate_alert(self, alert: Alert, update: IndicatorUpdate) -> None:
        """Check whether a single alert's condition is met and fire if so."""
        # Cooldown guard.
        if alert.last_triggered_at and alert.cooldown_seconds > 0:
            try:
                last = datetime.fromisoformat(alert.last_triggered_at)
                elapsed = (datetime.now(timezone.utc) - last).total_seconds()
                if elapsed < alert.cooldown_seconds:
                    return
            except ValueError:
                pass

        # Max-trigger guard.
        if alert.max_triggers is not None and alert.trigger_count >= alert.max_triggers:
            await self.store.disable_alert(alert.id)
            return

        # Evaluate the condition against the latest indicator snapshot.
        indicators = dict(update.indicators)
        try:
            _validate_filter_syntax(alert.condition)
            triggered = evaluate_filter(alert.condition, indicators)
        except FilterError as e:
            logger.error(f"Invalid alert condition for alert {alert.id}: {e}")
            return
        except Exception as e:
            logger.error(f"Failed to evaluate alert {alert.id}: {e}")
            return

        if not triggered:
            return

        payload = {
            "alert_id": alert.id,
            "symbol": alert.symbol,
            "exchange": alert.exchange,
            "timeframe": alert.timeframe,
            "condition": alert.condition,
            "indicators": update.indicators,
            "timestamp": update.timestamp,
            "trigger_count": alert.trigger_count + 1,
        }
        success = await deliver_webhook(alert.webhook_url, payload, self.http_client)
        if success:
            await self.store.update_trigger(alert.id)
            if (
                alert.max_triggers is not None
                and alert.trigger_count + 1 >= alert.max_triggers
            ):
                await self.store.disable_alert(alert.id)


# Global lifespan-managed instances (populated when the server starts).
_alert_store: Optional[AlertStore] = None
_alert_engine: Optional[AlertEngine] = None
_alert_engine_task: Optional[asyncio.Task] = None
_http_client: Optional[httpx.AsyncClient] = None


@lifespan
async def tradingview_lifespan(server):
    """Initialize the alert store, HTTP client, and background alert engine."""
    global _alert_store, _alert_engine, _alert_engine_task, _http_client

    _http_client = httpx.AsyncClient()
    _alert_store = AlertStore(ALERTS_DB_PATH)
    await _alert_store.initialize()
    _alert_engine = AlertEngine(_alert_store, _http_client)
    _alert_engine_task = asyncio.create_task(_alert_engine.run())

    logger.info("Alert engine started")
    yield {"alert_store": _alert_store, "alert_engine": _alert_engine}

    logger.info("Shutting down alert engine")
    _alert_engine.shutdown()
    _alert_engine_task.cancel()
    try:
        await _alert_engine_task
    except asyncio.CancelledError:
        pass
    await _http_client.aclose()


# Initialize FastMCP server with a stable identifier Claude expects
mcp = FastMCP("tradingview", lifespan=tradingview_lifespan)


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


@mcp.tool
async def stream_indicators(
    symbol: str,
    indicators: List[str],
    exchange: str = "BINANCE",
    timeframe: str = "1h",
    duration_seconds: int = DEFAULT_STREAM_DURATION_SECONDS,
    max_updates: int = DEFAULT_STREAM_MAX_UPDATES,
    indicator_poll_interval: float = DEFAULT_STREAM_INDICATOR_POLL_INTERVAL,
) -> Dict[str, Any]:
    """
    Open a real-time TradingView WebSocket stream for a symbol and collect
    indicator updates as they change.

    The stream combines live OHLCV data from the TradingView WebSocket with
    periodic indicator snapshots for the requested indicator set. The tool
    returns the collected updates once the stream completes.

    Args:
        symbol: Trading symbol (e.g., "BTCUSD", "AAPL")
        indicators: List of indicator names to watch (e.g., ["RSI", "MACD"])
        exchange: Exchange name (default: "BINANCE")
        timeframe: Chart timeframe (default: "1h")
        duration_seconds: How long to stream before returning (default: 30)
        max_updates: Maximum number of updates to collect (default: 100)
        indicator_poll_interval: Seconds between indicator polls (default: 5.0)

    Returns:
        Dictionary containing the collected streaming indicator updates
    """
    try:
        if not indicators:
            return {
                "success": False,
                "symbol": symbol,
                "exchange": exchange,
                "timeframe": timeframe,
                "error": "indicators list must not be empty",
            }
        if len(indicators) > _MAX_INDICATORS:
            return {
                "success": False,
                "symbol": symbol,
                "exchange": exchange,
                "timeframe": timeframe,
                "error": f"indicators list exceeds the maximum of {_MAX_INDICATORS}",
            }
        _validate_timeframe(timeframe)

        logger.info(
            f"Streaming indicators for {symbol} on {exchange} ({timeframe}) "
            f"for {duration_seconds}s or {max_updates} updates"
        )

        client = _STREAM_CLIENT_CLASS(
            exchange, symbol, timeframe, indicators, indicator_poll_interval
        )
        stop_event = asyncio.Event()
        updates: List[Dict[str, Any]] = []

        async def _collector() -> None:
            async for update in client.stream(stop_event):
                updates.append(
                    {
                        "timestamp": update.timestamp,
                        "symbol": update.symbol,
                        "exchange": update.exchange,
                        "timeframe": update.timeframe,
                        "indicators": update.indicators,
                    }
                )
                if len(updates) >= max_updates:
                    stop_event.set()
                    break

        collector_task = asyncio.create_task(_collector())
        try:
            await asyncio.wait_for(collector_task, timeout=duration_seconds)
        except asyncio.TimeoutError:
            stop_event.set()
            try:
                await asyncio.wait_for(collector_task, timeout=5.0)
            except asyncio.TimeoutError:
                collector_task.cancel()

        logger.info(f"Stream complete for {symbol}: {len(updates)} updates collected")
        return {
            "success": True,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "duration_seconds": duration_seconds,
            "max_updates": max_updates,
            "updates_collected": len(updates),
            "updates": updates,
        }

    except Exception as e:
        logger.error(f"Error streaming indicators for {symbol}: {e}")
        return {
            "success": False,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": timeframe,
            "error": str(e),
        }


@mcp.tool
async def set_alert(
    symbol: str,
    condition: str,
    webhook_url: str,
    indicators: List[str],
    exchange: str = "BINANCE",
    timeframe: str = "1h",
    max_triggers: Optional[int] = None,
    cooldown_seconds: int = 0,
) -> Dict[str, Any]:
    """
    Register a price or indicator alert that fires a webhook when its condition
    becomes true.

    The *condition* uses the same expression syntax as the `screener` tool, so
    you can write alerts like "RSI < 30" or "close > 70000 AND MACD.macd > MACD.signal".

    Args:
        symbol: Trading symbol (e.g., "BTCUSD", "AAPL")
        condition: Boolean indicator expression (e.g., "RSI < 30")
        webhook_url: URL to POST to when the alert fires
        indicators: Indicator names referenced by the condition (e.g., ["RSI"])
        exchange: Exchange name (default: "BINANCE")
        timeframe: Chart timeframe (default: "1h")
        max_triggers: Maximum number of times the alert may fire (default: unlimited)
        cooldown_seconds: Minimum seconds between repeat triggers (default: 0)

    Returns:
        Dictionary describing the created alert
    """
    try:
        if not condition or not isinstance(condition, str):
            return {
                "success": False,
                "error": "condition must be a non-empty string",
            }
        if len(condition) > _MAX_FILTER_LEN:
            return {
                "success": False,
                "error": f"condition exceeds the maximum length of {_MAX_FILTER_LEN}",
            }
        if not webhook_url or not isinstance(webhook_url, str):
            return {
                "success": False,
                "error": "webhook_url must be a non-empty string",
            }
        if len(webhook_url) > _MAX_WEBHOOK_URL_LEN:
            return {
                "success": False,
                "error": f"webhook_url exceeds the maximum length of {_MAX_WEBHOOK_URL_LEN}",
            }
        if not indicators:
            return {
                "success": False,
                "error": "indicators list must not be empty",
            }
        if len(indicators) > _MAX_INDICATORS:
            return {
                "success": False,
                "error": f"indicators list exceeds the maximum of {_MAX_INDICATORS}",
            }
        _validate_timeframe(timeframe)
        try:
            _validate_filter_syntax(condition)
        except FilterError as e:
            return {
                "success": False,
                "error": f"Invalid condition: {e}",
            }

        if _alert_store is None:
            return {
                "success": False,
                "error": "Alert store is not initialized; server lifespan has not started",
            }

        total = len(await _alert_store.list_alerts())
        if total >= _MAX_ALERTS:
            return {
                "success": False,
                "error": f"Maximum number of alerts ({_MAX_ALERTS}) reached",
            }

        alert = Alert(
            id=None,
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            indicators=list(indicators),
            condition=condition,
            webhook_url=webhook_url,
            enabled=True,
            max_triggers=max_triggers,
            cooldown_seconds=cooldown_seconds,
        )
        created = await _alert_store.create_alert(alert)

        logger.info(f"Created alert {created.id} for {symbol}: {condition}")
        return {
            "success": True,
            "alert": created.to_dict(),
        }

    except Exception as e:
        logger.error(f"Error creating alert for {symbol}: {e}")
        return {
            "success": False,
            "error": str(e),
        }


@mcp.tool
async def list_alerts(enabled_only: bool = False) -> Dict[str, Any]:
    """
    List all registered alerts, optionally filtering to enabled alerts only.

    Args:
        enabled_only: If True, return only enabled alerts (default: False)

    Returns:
        Dictionary containing the list of alerts
    """
    try:
        if _alert_store is None:
            return {
                "success": False,
                "error": "Alert store is not initialized; server lifespan has not started",
            }

        alerts = await _alert_store.list_alerts(enabled_only=enabled_only)
        return {
            "success": True,
            "count": len(alerts),
            "alerts": [alert.to_dict() for alert in alerts],
        }

    except Exception as e:
        logger.error(f"Error listing alerts: {e}")
        return {
            "success": False,
            "error": str(e),
        }


@mcp.tool
async def delete_alert(alert_id: int) -> Dict[str, Any]:
    """
    Delete an alert by its id.

    Args:
        alert_id: The id of the alert to delete

    Returns:
        Dictionary indicating whether the alert was deleted
    """
    try:
        if _alert_store is None:
            return {
                "success": False,
                "error": "Alert store is not initialized; server lifespan has not started",
            }

        deleted = await _alert_store.delete_alert(alert_id)
        if deleted:
            logger.info(f"Deleted alert {alert_id}")
            return {
                "success": True,
                "alert_id": alert_id,
                "deleted": True,
            }
        else:
            return {
                "success": False,
                "alert_id": alert_id,
                "error": "Alert not found",
            }

    except Exception as e:
        logger.error(f"Error deleting alert {alert_id}: {e}")
        return {
            "success": False,
            "alert_id": alert_id,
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

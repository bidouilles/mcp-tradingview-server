"""Offline mocks for tradingview_scraper used by the E2E test server."""

import asyncio
import sys
import time

INDICATORS_DATA = {
    "RSI": 55.4321,
    "RSI[1]": 52.1234,
    "MACD.macd": 123.4567,
    "MACD.signal": 120.0,
    "EMA10": 65000.0,
    "EMA20": 64000.0,
    "EMA50": 63000.0,
    "SMA10": 64500.0,
    "SMA20": 63500.0,
    "SMA50": 62500.0,
    "HullMA9": 65100.0,
    "VWMA": 64900.0,
    "ADX": 25.5,
    "ADX+DI": 30.0,
    "ADX-DI": 20.0,
    "Stoch.K": 75.0,
    "Stoch.D": 70.0,
    "Stoch.RSI.K": 80.0,
    "CCI20": 110.0,
    "Mom": 0.75,
    "UO": 55.0,
    "W.R": -20.0,
    "AO": 1.25,
    "BBPower": 0.5,
    "Ichimoku.BLine": 64800.0,
    "close": 66000.0,
    "Recommend.All": 0.2,
    "Recommend.MA": 0.1,
    "Recommend.Other": 0.3,
    "Rec.RSI": 0.0,
    "Rec.MACD": 0.0,
    "Pivot.M.Classic.S1": 63000.0,
    "Pivot.M.Classic.Middle": 65000.0,
    "Pivot.M.Classic.R1": 67000.0,
    "Pivot.M.Fibonacci.S1": 63500.0,
    "Pivot.M.Fibonacci.Middle": 65000.0,
    "Pivot.M.Fibonacci.R1": 66500.0,
    "Pivot.M.Camarilla.S1": 64500.0,
    "Pivot.M.Camarilla.Middle": 65000.0,
    "Pivot.M.Camarilla.R1": 65500.0,
    "Pivot.M.Woodie.S1": 63200.0,
    "Pivot.M.Woodie.Middle": 65100.0,
    "Pivot.M.Woodie.R1": 67100.0,
    "Pivot.M.Demark.S1": 63400.0,
    "Pivot.M.Demark.Middle": 65000.0,
}

OHLCV_DATA = [
    {"index": 0, "timestamp": 1700000000, "open": 65000.0, "high": 66000.0, "low": 64000.0, "close": 65500.0, "volume": 100.5},
    {"index": 1, "timestamp": 1700000100, "open": 65500.0, "high": 67000.0, "low": 65000.0, "close": 66500.0, "volume": 150.2},
    {"index": 2, "timestamp": 1700000200, "open": 66500.0, "high": 67500.0, "low": 66000.0, "close": 67000.0, "volume": 200.0},
    {"index": 3, "timestamp": 1700000300, "open": 67000.0, "high": 68000.0, "low": 66500.0, "close": 67500.0, "volume": 250.0},
    {"index": 4, "timestamp": 1700000400, "open": 67500.0, "high": 68500.0, "low": 67000.0, "close": 68000.0, "volume": 300.0},
]

# Symbol-specific indicator overrides for testing screener/batch filters.
# Any symbol listed here gets a copy of INDICATORS_DATA with these patches applied.
SYMBOL_OVERRIDES = {
    "OVERSOLD": {"RSI": 25.0},
    "WEAK": {"RSI": 28.0, "EMA20": 62000.0, "EMA50": 63000.0},
    "BEARISH": {"EMA20": 62000.0, "EMA50": 63000.0},
    "NOEMA20": {"EMA20": None},  # Removes the key so filters can exercise missing data.
}


class FakeIndicators:
    """Drop-in replacement for tradingview_scraper.symbols.technicals.Indicators."""

    def __init__(self, export_result: bool = False, export_type: str = "json"):
        self.export_result = export_result
        self.export_type = export_type

    def scrape(
        self,
        exchange: str = "BITSTAMP",
        symbol: str = "BTCUSD",
        timeframe: str = "1d",
        indicators=None,
        allIndicators: bool = False,
    ) -> dict:
        """Return a canned indicator snapshot (or a failure/exception for special symbols)."""
        if symbol == "INVALID":
            return {"status": "failed"}
        if symbol == "CRASH":
            raise RuntimeError("indicators scraper crashed")
        data = INDICATORS_DATA.copy()
        overrides = SYMBOL_OVERRIDES.get(symbol, {})
        for key, value in overrides.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        return {"status": "success", "data": data}


class FakeStreamer:
    """Drop-in replacement for tradingview_scraper.symbols.stream.Streamer."""

    def __init__(
        self,
        export_result: bool = False,
        export_type: str = "json",
        websocket_jwt_token: str = "unauthorized_user_token",
    ):
        self.export_result = export_result
        self.export_type = export_type

    def stream(
        self,
        exchange: str,
        symbol: str,
        timeframe: str = "1m",
        numb_price_candles: int = 10,
        indicators=None,
    ) -> dict:
        """Return a canned OHLCV stream sliced to the requested candle count."""
        if symbol == "INVALID":
            raise RuntimeError("Streamer refused to stream INVALID symbol")
        return {
            "ohlc": OHLCV_DATA[:numb_price_candles],
            "indicator": {},
        }


def install_mocks() -> None:
    """Replace real scraper classes with offline fakes before the server imports them."""
    import tradingview_scraper.symbols.technicals as technicals
    import tradingview_scraper.symbols.stream as stream

    technicals.Indicators = FakeIndicators
    stream.Streamer = FakeStreamer

    # If the server module has already been loaded, update its bindings too.
    server = sys.modules.get("tradingview_server")
    if server is not None:
        server.Indicators = FakeIndicators
        server.Streamer = FakeStreamer


class FakeStreamClient:
    """Offline, mockable stream client that yields synthetic indicator updates."""

    def __init__(
        self,
        exchange: str,
        symbol: str,
        timeframe: str,
        indicators=None,
        poll_interval: float = 5.0,
    ):
        self.exchange = exchange
        self.symbol = symbol
        self.timeframe = timeframe
        self.indicators = list(indicators) if indicators else []
        self.poll_interval = poll_interval

    async def stream(self, stop_event: asyncio.Event):
        """Yield a small number of synthetic updates, then wait for stop_event."""
        from tradingview_server import IndicatorUpdate

        for i in range(5):
            if stop_event.is_set():
                break
            indicators = {}
            for name in self.indicators:
                if name in INDICATORS_DATA:
                    indicators[name] = INDICATORS_DATA[name]
                elif name.upper() in INDICATORS_DATA:
                    indicators[name] = INDICATORS_DATA[name.upper()]
            indicators["close"] = 65000.0 + i * 100.0
            yield IndicatorUpdate(
                timestamp=time.time(),
                symbol=self.symbol,
                exchange=self.exchange,
                timeframe=self.timeframe,
                indicators=indicators,
            )
            await asyncio.sleep(0.01)


def install_server_mocks() -> None:
    """Install mocks that require the tradingview_server module to be loaded."""
    import tradingview_server

    tradingview_server.set_stream_client_class(FakeStreamClient)
    tradingview_server.Indicators = FakeIndicators
    tradingview_server.Streamer = FakeStreamer


install_mocks()

from urllib.parse import parse_qs, urlparse

import pytest

from tradingview_server import get_specific_indicators

SCANNER = {
    "RSI": 37.2,
    "RSI[1]": 36.9,
    "Stoch.RSI.K": 12.5,
    "Rec.Stoch.RSI": 1,
    "EMA20": 49094.0,
    "EMA200": 69200.0,
    "MACD.macd": -3975.0,
}


class FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


@pytest.fixture
def scanner(monkeypatch):
    def fake_get(url, **_):
        fields = parse_qs(urlparse(url).query)["fields"][0].split(",")
        return FakeResponse({f: SCANNER[f] for f in fields if f in SCANNER})

    monkeypatch.setattr("tradingview_scraper.symbols.technicals.requests.get", fake_get)


@pytest.mark.asyncio
async def test_returns_exactly_the_requested_indicators(scanner):
    result = await get_specific_indicators("BTCUSDT", ["RSI", "EMA20", "MACD.macd"], timeframe="1d")

    assert result["success"]
    assert result["indicators"] == {"RSI": 37.2, "EMA20": 49094.0, "MACD.macd": -3975.0}


@pytest.mark.asyncio
async def test_unknown_indicator_is_an_error(scanner):
    result = await get_specific_indicators("BTCUSDT", ["NOPE"], timeframe="1d")

    assert not result["success"]
    assert "Unsupported indicators: NOPE" in result["error"]
